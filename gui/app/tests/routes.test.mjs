import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { EventEmitter, once } from "node:events";
import { appendFileSync } from "node:fs";
import { chmod, cp, mkdir, mkdtemp, readdir, readFile, realpath, rename, rm, symlink, truncate, unlink, utimes, writeFile } from "node:fs/promises";
import { createServer, globalAgent, request as httpRequest } from "node:http";
import { connect } from "node:net";
import { homedir, tmpdir } from "node:os";
import path from "node:path";
import test, { after } from "node:test";
import { parse as parseToml } from "smol-toml";
import { exploreSchedules } from "./support/schedule.mjs";
import { dataEnvironment } from "./workspace-fixture.mjs";

const { createRequestHandler } = await import("../dist/web/src/server/routes.js");
const { bundleStateIO, loadBundleState, replaceBundleContext } = await import("../dist/web/src/server/bundle-state.js");
const { loadLocalizedBundle } = await import("../dist/web/src/server/bundle-loader.js");
const { streamNDJSON } = await import("../dist/web/src/server/ndjson.js");
const { hasUnsafeLocalPathComponents } = await import("../dist/web/src/server/next-local-path.js");
const { isLocalDesktopRequest, takeApiToken } = await import("../dist/web/src/server/request-guard.js");
const { recordWorkspaceMove } = await import("../dist/web/src/server/users-workspace.js");
const { appSettingsPath } = await import("../dist/web/src/server/workspace-location.js");
const { systemNetworkCost } = await import("../dist/web/src/server/network-cost/detector.js");
const {
  isCloudOfflineAttributes,
  setNoRecallOpenerForTest,
  WINDOWS_FILE_ATTRIBUTE_DIRECTORY,
  WINDOWS_FILE_ATTRIBUTE_OFFLINE,
  WINDOWS_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
  WINDOWS_FILE_ATTRIBUTE_RECALL_ON_OPEN,
} = await import("../dist/web/src/server/cloud-offline.js");

const apiToken = "test-token-0123456789abcdefghijklmnopqrstuvwxyz";
const apiClientSignals = new Map();
const liveTestServers = new Map();

async function listenTestServer(t, listener) {
  const server = createServer(listener);
  liveTestServers.set(server, t.name);
  server.once("close", () => liveTestServers.delete(server));
  t.after(() => new Promise((resolve) => {
    server.close(resolve);
    server.closeAllConnections();
    server.unref();
  }));
  await once(server.listen(0, "127.0.0.1"), "listening");
  return server;
}

async function mockJobServer(t, listener) {
  const token = randomUUID();
  const server = await listenTestServer(t, (request, response) => {
    // Ignore unrelated loopback traffic before it reaches the fixture's assertions.
    if (request.headers.authorization !== `Bearer ${token}`) return response.writeHead(401).end();
    return listener(request, response, token);
  });
  return { url: `http://127.0.0.1:${server.address().port}/v1`, token };
}

function testManifest() {
  return {
    id: "test-bundle",
    displayName: "Test Bundle",
    pages: [
      {
        id: "main",
        title: "Main",
        sections: [
          {
            id: "run",
            actions: [{ id: "run", title: "Run", command: { executable: "tool", arguments: ["{{sample}}"] } }],
            controls: [
              {
                id: "library",
                kind: "libraryList",
                label: "Library",
                dataSource: { path: "scripts/list.sh", arguments: ["{{sample}}"] },
                rowActions: [{ id: "delete", title: "Delete", command: { executable: "static-delete", arguments: ["{{row.id}}"] } }],
              },
              {
                id: "settings",
                kind: "configEditor",
                label: "Settings",
                configFile: { path: "{{bundleWorkspace}}/config.toml" },
                settings: [{ id: "threads", key: "threads", label: "Threads", value: "4" }],
              },
            ],
          },
        ],
      },
    ],
    setup: { steps: [{ id: "node", kind: "pathTool", label: "Find Node", value: "node" }] },
  };
}

async function withTestServer(t, overrides = {}, { fresh = false, onRequestSettled, onRequestClosed, detectedCost = "unconstrained" } = {}) {
  t.mock.method(systemNetworkCost, "detect", async () => detectedCost);
  const client = new AbortController();
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-routes-"));
  const savedEnv = [];
  for (const [key, value] of Object.entries(dataEnvironment(tempRoot))) {
      savedEnv.push([key, process.env[key]]);
      process.env[key] = value;
  }
  // Register client abort FIRST (node:test t.after() runs FIFO), then server.close() in listenTestServer,
  // then env restore + rm(tempRoot) LAST so open requests/servers never fail rm(tempRoot) with EBUSY on Windows.
  let boundBaseURL;
  t.after(() => {
      if (boundBaseURL) apiClientSignals.delete(boundBaseURL);
      client.abort();
  });
  let serverRegistered = false;
  const registerTempCleanup = () => {
      t.after(() => {
          for (const [key, original] of savedEnv) {
              if (original === undefined) delete process.env[key];
              else process.env[key] = original;
          }
      });
      t.after(async () => {
          await rm(tempRoot, { force: true, recursive: true, maxRetries: 10, retryDelay: 50 });
      });
  };
  try {
  await writeFile(path.join(tempRoot, "index.html"), '<!doctype html><head><meta name="gfc-api-token" content=""></head>\n');
  if (!fresh) {
    await mkdir(path.dirname(appSettingsPath()), { recursive: true });
    await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "deferred" }));
  }

  const calls = { loadBundle: [], localizedLoads: [], runProcess: [], launchExternalProcess: [], shutdown: [] };
  const manifest = testManifest();
  const context = {
    addDevReloadClient() {},
    apiToken,
    appVersion: "1.2.3",
    bundleRoot: tempRoot,
    defaultLocale: "en",
    distRoot: tempRoot,
    dynamicActions: new Map(),
    enableDevReload: false,
    isOnlineOnlyPath: async () => false,
    async launchExternalProcess(executable, args, options = {}) {
      calls.launchExternalProcess.push({ executable, args, options });
    },
    localizedBundleLoader: {
      async load(locale, preferredLocales) {
        calls.localizedLoads.push({ locale, preferredLocales });
        return { manifest, labels: {} };
      },
    },
    async loadBundle(requestedSource) {
      calls.loadBundle.push(requestedSource);
      return { bundleRootPath: path.join(tempRoot, "workspace"), sourceRootPath: requestedSource };
    },
    manifest,
    maxBodyBytes: 1_048_576,
    repoRoot: path.resolve(".."),
    async runProcess(executable, args, options = {}) {
      calls.runProcess.push({ executable, args, options });
      await options.onStdout?.("hello from process\n");
      return { exitCode: 0, stdout: "ok\n", stderr: "" };
    },
    shutdown(reason) {
      calls.shutdown.push(reason);
    },
    sourceBundleRoot: tempRoot,
    webRoot: tempRoot,
    ...overrides,
  };

  const handle = createRequestHandler(context);
  const server = await listenTestServer(t, onRequestSettled || onRequestClosed ? async (request, response) => {
    if (onRequestClosed) response.once("close", () => onRequestClosed(request.url));
    try {
      await handle(request, response);
    } finally {
      onRequestSettled?.(request.url);
    }
  } : handle);
  serverRegistered = true;
  registerTempCleanup();
  const { port } = server.address();
  const baseURL = `http://127.0.0.1:${port}`;
  boundBaseURL = baseURL;
  apiClientSignals.set(baseURL, client.signal);
  return { baseURL, server, port, calls, context, tempRoot };
  } catch (error) {
    if (!serverRegistered) registerTempCleanup();
    throw error;
  }
}

function apiFetch(baseURL, route, { body, headers = {}, method } = {}) {
  if (route === "/api/setup/stream" && body && typeof body === "object") body = { setupRevision: 0, ...body };
  return fetch(`${baseURL}${route}`, {
    signal: apiClientSignals.get(baseURL),
    method: method ?? (body === undefined ? "GET" : "POST"),
    headers: {
      connection: "close",
      "x-gfc-token": apiToken,
      ...(body === undefined ? {} : { "content-type": "application/json" }),
      ...headers,
    },
    ...(body === undefined ? {} : { body: typeof body === "string" ? body : JSON.stringify(body) }),
  });
}

test("#2000: passive Next Jobs reads require a token, request local input paths and serialize Stop with snapshots", async (t) => {
  const cliToken = "example-cli-token";
  const slowList = Promise.withResolvers();
  let delayListing = false;
  let listing = false;
  const upstream = await listenTestServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    if (request.headers.authorization !== `Bearer ${cliToken}`) {
      response.writeHead(401).end();
    } else if (request.method === "GET" && url.pathname === "/v1/jobs" && url.searchParams.get("detail") === "1") {
      const finish = () => {
        listing = false;
        const inputs = request.headers["x-wgse-job-inputs"] === "1" ? { paths: ["/fixture/reads.bam"] } : undefined;
        response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ jobs: [{ id: "running", inputs }] }));
      };
      if (delayListing) {
        listing = true;
        slowList.resolve();
        const timer = setTimeout(finish, 100);
        response.once("close", () => clearTimeout(timer));
      } else {
        finish();
      }
    } else if (request.method === "DELETE" && url.pathname === "/v1/jobs/running") {
      if (listing) request.socket.destroy();
      else response.writeHead(202).end();
    } else if (url.pathname === "/v1/jobs/running") {
      const invocation = request.headers["x-wgse-job-invocation"] === "1"
        ? { command: "wgsextract reads sort --input '/fixture/reads with spaces.bam'", shell: "posix" }
        : undefined;
      const inputs = request.headers["x-wgse-job-inputs"] === "1" ? { paths: ["/fixture/reads.bam"] } : undefined;
      response.writeHead(200, { "content-type": "application/json" });
      response.end(JSON.stringify({ id: "running", invocation, inputs }));
    } else if (url.pathname === "/v1/jobs/running/log") {
      const full = url.searchParams.get("tail") === "0";
      if (!full && url.searchParams.get("max_bytes") !== "262144") return response.writeHead(400).end();
      response.writeHead(200, { "content-type": "text/plain", "x-wgse-log-truncated": full ? "0" : "1" });
      response.end(full ? "older\nlatest\n" : "latest\n");
    } else {
      response.writeHead(404).end();
    }
  });
  let connected = false;
  const address = () => ({
    url: `http://127.0.0.1:${upstream.address().port}/v1`,
    token: cliToken,
    concurrentJobEvents: false,
  });
  const manifest = { ...testManifest(), id: "wgs-extract" };
  const { baseURL } = await withTestServer(t, {
    manifest,
    jobServer: {
      async address() {
        connected = true;
        return address();
      },
      activeAddress: () => connected ? address() : undefined,
    },
  });
  assert.equal((await fetch(`${baseURL}/api/next/jobs`)).status, 401);
  assert.equal((await apiFetch(baseURL, "/api/next/jobs")).status, 503);
  const localJobs = await (await apiFetch(baseURL, "/api/next/jobs?connect=1")).json();
  assert.deepEqual(localJobs.jobs[0].inputs.paths, ["/fixture/reads.bam"]);
  const nextJob = await (await apiFetch(baseURL, "/api/next/jobs/running")).json();
  assert.match(nextJob.invocation.command, /reads with spaces/);
  assert.deepEqual(nextJob.inputs.paths, ["/fixture/reads.bam"]);
  const genericJob = await (await apiFetch(baseURL, "/v1/jobs/running", {
    headers: { "x-wgse-job-invocation": "1", "x-wgse-job-inputs": "1" },
  })).json();
  assert.deepEqual(genericJob, { id: "running" });
  assert.equal((await apiFetch(baseURL, "/api/next/jobs/stopped/events")).status, 503);
  assert.equal((await fetch(`${baseURL}/api/next/jobs/running/log`)).status, 401);
  const log = await apiFetch(baseURL, "/api/next/jobs/running/log");
  assert.equal(log.headers.get("x-wgse-log-truncated"), "1");
  assert.equal(await log.text(), "latest\n");
  const fullLog = new URL(log.headers.get("x-wgse-full-log"), baseURL);
  const download = await fetch(fullLog);
  assert.match(download.headers.get("content-disposition"), /^attachment;/);
  assert.equal(await download.text(), "older\nlatest\n");
  const otherJob = new URL(fullLog.pathname.replace("/running/", "/stopped/"), baseURL);
  assert.equal((await fetch(otherJob)).status, 404);
  assert.equal((await fetch(fullLog, { headers: { origin: "http://example.test" } })).status, 403);
  const removedRerun = await apiFetch(baseURL, "/api/next/jobs/stopped/rerun?resume=1&offline=0", {
    method: "POST",
    headers: { "content-type": "application/json" },
  });
  assert.equal(removedRerun.status, 404);

  delayListing = true;
  const snapshot = apiFetch(baseURL, "/api/next/jobs");
  await slowList.promise;
  assert.equal((await apiFetch(baseURL, "/api/next/jobs/running", { method: "DELETE" })).status, 202);
  assert.equal((await snapshot).status, 200);
});

test("#1992: Next reveals only current files in a saved job's allowed output receipt", async (t) => {
  const outputs = [];
  const inputs = [];
  const cliToken = "example-cli-result-token";
  let allowed = [];
  let saved = true;
  const upstream = await listenTestServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    const result = { inputs, outputs, ...(url.searchParams.get("full") === "1" ? { provenance: { version: "fixture-version" } } : {}) };
    const id = /^\/v1\/jobs\/(export|another)$/.exec(url.pathname)?.[1];
    const data = url.pathname === "/v1" ? { allowed_paths: allowed } : saved && id
      ? { id, op: "microarray", status: "succeeded", result } : undefined;
    if (request.headers.authorization !== `Bearer ${cliToken}`) return response.writeHead(401).end();
    response.writeHead(data ? 200 : 404, { "content-type": "application/json" }).end(JSON.stringify(data ?? {}));
  });
  const address = { url: `http://127.0.0.1:${upstream.address().port}/v1`, token: cliToken, concurrentJobEvents: false };
  const { baseURL, tempRoot, calls } = await withTestServer(t, {
    manifest: { ...testManifest(), id: "wgs-extract" },
    jobServer: { activeAddress: () => address },
  });
  const workspaceRoot = await realpath(tempRoot);
  const root = path.join(workspaceRoot, "allowed");
  const valid = path.join(root, "export.txt");
  const outside = path.join(tempRoot, "secret.txt");
  const notSaved = path.join(root, "not-saved.txt");
  const source = path.join(root, "source.vcf");
  const alias = path.join(tempRoot, "alias");
  await mkdir(root);
  await symlink(root, alias, process.platform === "win32" ? "junction" : "dir");
  await writeFile(valid, "kit");
  await writeFile(outside, "not an allowed output");
  await writeFile(notSaved, "created after the job ran");
  await writeFile(source, "data");
  const savedTime = new Date("2026-01-01T10:00:00Z");
  await utimes(source, savedTime, savedTime);
  allowed = [root];
  inputs.push({ path: source, role: "input", exists: true, size_bytes: 4, mtime: savedTime.toISOString() });
  outputs.push({ path: "https://example.invalid/export.txt" },
    { path: path.join(alias, "export.txt"), canonical_path: valid, role: "combined_kit", exists: true, size_bytes: 3 },
    { path: outside }, { path: notSaved, exists: false });

  const endpoint = "/api/next/jobs/export/outputs";
  const listOutputs = async () => {
    const body = await (await apiFetch(baseURL, endpoint)).json();
    const serialized = JSON.stringify(body);
    assert.ok(!serialized.includes(JSON.stringify(root).slice(1, -1)));
    assert.doesNotMatch(serialized, /"(?:\/|[a-z]:\\\\|\\\\\\\\)|\{\{/i);
    return body;
  };
  assert.equal((await fetch(`${baseURL}${endpoint}`)).status, 401);
  const { files, folderReceipt, source: verified } = await listOutputs();
  assert.deepEqual(files.map(({ name, state, outputIndex }) => [name, state, outputIndex]),
    [["export.txt", "available", 1], ["secret.txt", "denied", 2], ["not-saved.txt", "not_saved", 3]]);
  assert.equal(folderReceipt, undefined);
  assert.equal(verified.name, "source.vcf");
  assert.match(verified.id, /^[a-f0-9]{64}$/);
  const reusePath = (receipt, job = "export") => `/api/next/jobs/${job}/source/${receipt}/reuse`;
  const reuse = (receipt, job) => apiFetch(baseURL, reusePath(receipt, job), {
    method: "POST", headers: { "content-type": "application/json" },
  });
  assert.equal((await fetch(`${baseURL}${reusePath(verified.receipt)}`, { method: "POST" })).status, 401);
  assert.equal((await apiFetch(baseURL, reusePath(verified.receipt))).status, 404);
  assert.deepEqual(await (await reuse(verified.receipt)).json(), { path: source });
  assert.equal((await reuse(verified.receipt, "another")).status, 409);
  assert.equal((await reuse(files[0].receipt)).status, 409);
  allowed = [];
  assert.equal((await reuse(verified.receipt)).status, 403);
  allowed = [root];
  const sibling = path.join(root, "sibling.txt");
  await writeFile(sibling, "sibling");
  const otherFolder = path.join(root, "elsewhere");
  await mkdir(otherFolder);
  const otherFile = path.join(otherFolder, "other.txt");
  await writeFile(otherFile, "other");
  outputs.push({ path: sibling, exists: true }, { path: otherFile, exists: true });
  const originalOutputs = outputs.splice(0, 4);
  outputs.unshift(originalOutputs[1]);
  assert.equal((await listOutputs()).folderReceipt, undefined);
  outputs.pop();
  assert.equal((await listOutputs()).folderReceipt, files[0].receipt);
  const externalFolder = path.join(path.dirname(workspaceRoot), `external-${path.basename(workspaceRoot)}`);
  await mkdir(externalFolder);
  t.after(() => rm(externalFolder, { recursive: true, force: true }));
  const externalFile = path.join(externalFolder, "external.txt");
  await writeFile(externalFile, "external");
  allowed = [root, externalFolder];
  outputs.splice(0, outputs.length, { path: externalFile, exists: true });
  const external = await listOutputs();
  assert.ok(external.folderReceipt);
  assert.equal(external.folderReceipt, external.files[0].receipt);
  allowed = [root];
  outputs.splice(0, outputs.length, ...originalOutputs);
  await writeFile(source, "swap");
  await utimes(source, new Date("2026-01-01T10:00:01Z"), new Date("2026-01-01T10:00:01Z"));
  assert.equal((await listOutputs()).source, undefined);
  assert.equal((await reuse(verified.receipt)).status, 409);
  const show = (receipt, job = "export") => apiFetch(baseURL, `/api/next/jobs/${job}/outputs/${receipt}/reveal`, {
    method: "POST", headers: { "content-type": "application/json" },
  });
  assert.equal((await show(files[0].receipt, "another")).status, 409);
  assert.equal((await show(files[1].receipt)).status, 403);
  assert.equal((await show(files[2].receipt)).status, 404);
  assert.equal((await apiFetch(baseURL, "/api/result/open", { body: { path: valid, reveal: true } })).status, 403);
  assert.equal(calls.runProcess.length, 0);
  assert.equal(calls.launchExternalProcess.length, 0);
  assert.equal((await show(files[0].receipt)).status, 200);
  assert.equal(calls.runProcess.length, 0);
  assert.equal(calls.launchExternalProcess.length, 1);
  allowed = [];
  assert.equal((await show(files[0].receipt)).status, 403);
  allowed = [root];
  assert.equal((await apiFetch(baseURL, `${endpoint}?path=${encodeURIComponent(outside)}`)).status, 400);
  assert.deepEqual(await (await apiFetch(baseURL, "/api/next/jobs/export/provenance")).json(),
    { provenance: { version: "fixture-version" } });

  await writeFile(valid, "different contents");
  assert.equal((await show(files[0].receipt)).status, 409);
  await unlink(valid);
  assert.equal((await show(files[0].receipt)).status, 404);
  if (process.platform !== "win32") {
    const other = path.join(root, "different");
    await mkdir(other);
    await writeFile(path.join(other, "export.txt"), "kit");
    await unlink(alias);
    await symlink(other, alias, "dir");
    assert.equal((await show(files[0].receipt)).status, 403);
  }
  saved = false;
  assert.equal((await show(files[0].receipt)).status, 404);
  assert.equal(calls.runProcess.length, 0);
  assert.equal(calls.launchExternalProcess.length, 1);
});

test("#2009: Relatedness reads only unchanged, allowed TSVs from a successful job receipt", async (t) => {
  const token = "fixture-cli-relatedness";
  const outputs = [];
  let roots = [];
  const upstream = await listenTestServer(t, (request, response) => {
    if (request.headers.authorization !== `Bearer ${token}`) return response.writeHead(401).end();
    const id = request.url.split("/").at(-1);
    const data = request.url === "/v1" ? { allowed_paths: roots } : {
      id, op: id === "compare" ? "ancestry/relate" : "ancestry/admixture", status: "succeeded", result: { outputs },
    };
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(data));
  });
  const { baseURL, tempRoot } = await withTestServer(t, {
    manifest: { ...testManifest(), id: "wgs-extract" },
    jobServer: { activeAddress: () => ({ url: `http://127.0.0.1:${upstream.address().port}/v1`, token }) },
  });
  const canonical = await realpath(tempRoot);
  const root = path.join(canonical, "allowed");
  roots = [root];
  await mkdir(root);
  async function save(file, role, text) {
    const mtime = new Date("2026-12-05T15:04:00Z");
    await writeFile(file, text);
    await utimes(file, mtime, mtime);
    outputs.push({ path: file, role, exists: true, size_bytes: Buffer.byteLength(text), mtime: mtime.toISOString() });
  }
  const file = path.join(root, "relate.pairs.tsv");
  const pairs = "sample_a\tsample_b\trelatedness\nfirst\tsecond\t0.5\n";
  await save(file, "relate_pairs", pairs);
  await save(path.join(canonical, "relate.samples.tsv"), "relate_samples", "outside the allowed folder");
  const endpoint = "/api/next/jobs/compare/relatedness";
  assert.equal((await fetch(`${baseURL}${endpoint}`)).status, 401);
  assert.equal((await apiFetch(baseURL, "/api/next/jobs/ancestry/relatedness")).status, 404);
  assert.equal((await apiFetch(baseURL, `${endpoint}?path=other.tsv`)).status, 400);
  assert.deepEqual(await (await apiFetch(baseURL, endpoint)).json(), { pairs });
  await writeFile(file, pairs.replace("0.5", "0.2"));
  await utimes(file, new Date("2026-12-06"), new Date("2026-12-06"));
  assert.deepEqual(await (await apiFetch(baseURL, endpoint)).json(), {});
});

test("#2009: browser file actions only serve current opaque receipts, with ranges and isolated HTML", async (t) => {
  const outputs = [];
  const library = [];
  let allowed = [];
  const report = "<!doctype html><h1>QC report</h1><script>window.fixtureRan = true;</script>";
  const privateLog = "Input: /private/sample.bam\nOutput folder: /private/results\n";
  const upstream = await listenTestServer(t, (request, response) => {
    if (request.headers.authorization !== `Bearer ${apiToken}`) return response.writeHead(401).end();
    const url = new URL(request.url, "http://localhost");
    const job = /^\/v1\/jobs\/(qc|other)$/.exec(url.pathname)?.[1];
    if (url.pathname === "/v1/jobs/qc/log") {
      const raw = url.search === "?raw=1";
      const partial = raw && request.headers.range === "bytes=1-2";
      const content = partial ? privateLog.slice(1, 3) : privateLog;
      response.writeHead(partial ? 206 : 200, {
        "content-type": raw ? "application/octet-stream" : "text/plain",
        "content-length": content.length,
        ...(partial ? { "content-range": `bytes 1-2/${privateLog.length}` } : {}),
      });
      return response.end(request.method === "HEAD" ? undefined : content);
    }
    const data = url.pathname === "/v1" ? { allowed_paths: allowed }
      : url.pathname === "/v1/library" ? {
        people: [], unassigned: library.map((file) => url.search ? file : { id: file.id, name: file.name }),
        unlisted: [{ name: "not listed" }],
      } : job ? { id: job, status: "succeeded", result: { outputs } } : undefined;
    return response.writeHead(data ? 200 : 404, { "content-type": "application/json" }).end(JSON.stringify(data ?? {}));
  });
  const address = { url: `http://127.0.0.1:${upstream.address().port}/v1`, token: apiToken, concurrentJobEvents: true };
  let savePath;
  let pickerCalls = 0;
  const picker = await listenTestServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    if (request.headers["x-gfc-token"] !== apiToken || url.pathname !== "/pick" ||
        url.searchParams.get("kind") !== "save" || !["QC.html", "qc.log"].includes(url.searchParams.get("filename"))) {
      return response.writeHead(400, { "content-type": "application/json" }).end("{}");
    }
    pickerCalls++;
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(
      savePath ? { path: savePath } : { cancelled: true },
    ));
  });
  const { baseURL, tempRoot } = await withTestServer(t, {
    manifest: { ...testManifest(), id: "wgs-extract" },
    hostnames: ["review.test"],
    nativePicker: { port: picker.address().port, token: apiToken },
    jobServer: { activeAddress: () => address, address: async () => address },
  });
  const root = path.join(await realpath(tempRoot), "allowed");
  const html = path.join(root, "QC.html");
  const large = path.join(root, "résumé.zip");
  const outside = path.join(path.dirname(root), "private.txt");
  const linked = path.join(root, "external.txt");
  await mkdir(root);
  await writeFile(html, report);
  await writeFile(large, "bytes from the archive");
  await truncate(large, 2 ** 31);
  await writeFile(outside, "private");
  if (process.platform !== "win32") await symlink(outside, linked);
  allowed = [root];
  outputs.push({ path: html }, { path: large }, { path: outside }, { path: linked }, { path: root });
  const entry = { id: createHash("sha256").update(large).digest("hex"), name: path.basename(large), location: large };
  library.push(entry);
  const receiptRoute = "/api/next/jobs/qc/outputs";
  const receipt = await (await apiFetch(baseURL, receiptRoute)).json();
  const [view, download, denied, link, directory] = receipt.files.map(({ receipt }) => `/api/next/files/jobs/qc/${receipt}`);
  assert.equal(receipt.files[0].viewable, true);
  assert.equal(receipt.files[1].viewable, false);
  const remoteHeaders = { host: `review.test:${new URL(baseURL).port}` };
  const rawRequest = (target, options = {}) => new Promise((resolve, reject) => {
    const req = httpRequest(baseURL, {
      agent: false,
      path: target, method: options.method, headers: { "x-gfc-token": apiToken, ...options.headers },
    }, async (response) => {
      try {
        const parts = [];
        for await (const chunk of response) parts.push(chunk);
        resolve({ status: response.statusCode, body: Buffer.concat(parts).toString("utf8") });
      } catch (error) {
        reject(error);
      }
    });
    t.after(() => req.destroy());
    req.on("error", reject);
    req.end();
  });
  const remote = await rawRequest(receiptRoute, { headers: remoteHeaders });
  assert.equal(remote.status, 200);
  assert.equal(JSON.parse(remote.body).folderReceipt, undefined);
  assert.equal((await rawRequest(`${view}/reveal`, { method: "POST", headers: {
    ...remoteHeaders, "content-type": "application/json",
  } })).status, 403);
  const preview = await apiFetch(baseURL, `${view}/view`);
  assert.equal(preview.status, 200);
  assert.match(preview.headers.get("content-type"), /^text\/html\b/);
  assert.match(preview.headers.get("content-security-policy"), /^sandbox; default-src 'none'/);
  assert.equal(preview.headers.get("x-content-type-options"), "nosniff");
  assert.equal(await preview.text(), report);
  assert.equal((await apiFetch(baseURL, `${download}/view`)).status, 415);
  const url = `${download}/download`;
  const prepare = await apiFetch(baseURL, url, { method: "POST", headers: { "content-type": "application/json" } });
  assert.equal(prepare.status, 200);
  const grant = prepare.headers.get("set-cookie");
  assert.ok(grant.includes(`Path=${url};`) && grant.includes("HttpOnly") && grant.includes("SameSite=Strict"));
  assert.equal((await fetch(`${baseURL}${url}`)).status, 401);
  const headers = { cookie: grant.split(";")[0], range: "bytes=1-4" };
  const partial = await fetch(`${baseURL}${url}`, { headers });
  assert.equal(partial.status, 206);
  assert.equal(partial.headers.get("content-range"), "bytes 1-4/2147483648");
  assert.match(partial.headers.get("content-disposition"), /^attachment;.*filename\*=UTF-8''r%C3%A9sum%C3%A9\.zip$/);
  assert.equal(await partial.text(), "ytes");
  assert.equal((await fetch(`${baseURL}${view}/view`, { headers })).status, 401);
  assert.equal((await fetch(`${baseURL}${url}`, { headers: { ...headers, "x-gfc-token": "wrong" } })).status, 401);
  assert.equal((await apiFetch(baseURL, url, { headers: { range: "bytes=-0" } })).status, 416);
  for (const suffix of [
    `/jobs/other/${receipt.files[0].receipt}/view`, `/jobs/qc/${"A".repeat(43)}/view`,
    "/jobs/qc/%2e%2e%2fprivate.txt/view", "/jobs/qc/%2Fetc%2Fpasswd/download",
    `/jobs/qc/extra/%2e%2e/${receipt.files[0].receipt}/view`,
    `/library/${"f".repeat(64)}/download`,
  ]) {
    // Send the raw target so the test also exercises server-side URL normalization.
    const { status } = await rawRequest(`/api/next/files${suffix}`);
    assert.equal(status, 404);
  }
  assert.equal((await apiFetch(baseURL, `${denied}/download`)).status, 403);
  assert.equal((await apiFetch(baseURL, `${directory}/download`)).status, 403);
  if (process.platform !== "win32") assert.equal((await apiFetch(baseURL, `${link}/download`)).status, 403);
  const listed = await rawRequest("/api/next/library", { headers: remoteHeaders });
  assert.equal(listed.status, 200);
  assert.deepEqual(JSON.parse(listed.body), { people: [], unassigned: [{ id: entry.id, name: entry.name }] });
  const lib = await apiFetch(baseURL, `/api/next/files/library/${entry.id}/download`, { headers: { range: "bytes=0-4" } });
  assert.equal(await lib.text(), "bytes");
  // #2223: job outputs evicted to online-only in the library refuse download, view and save with 409.
  entry.status = "online_only";
  for (const [target, options] of [
    [`${download}/download`, { method: "POST", headers: { "content-type": "application/json" } }],
    [`${download}/download`, {}],
    [`${download}/save`, { method: "POST", headers: { "content-type": "application/json" } }],
  ]) {
    const blocked = await apiFetch(baseURL, target, options);
    assert.equal(blocked.status, 409);
    assert.match(await blocked.text(), /available on this device first/);
  }
  delete entry.status;
  const logPreview = "/api/next/jobs/qc/log";
  const logDownload = "/api/next/files/logs/qc/download";
  const nativeOptions = { method: "POST", headers: { "content-type": "application/json" } };
  for (const [endpoint, options] of [
    [logPreview, {}], [logDownload, {}], [logDownload, nativeOptions],
    ["/api/next/files/logs/qc/save", nativeOptions], [`${view}/save`, nativeOptions],
  ]) {
    const rejected = await rawRequest(endpoint, { ...options, headers: { ...options.headers, ...remoteHeaders } });
    assert.equal(rejected.status, 403);
    assert.doesNotMatch(rejected.body, /\/private\//);
  }
  assert.equal(pickerCalls, 0);
  const previewLog = await apiFetch(baseURL, logPreview);
  assert.equal(await previewLog.text(), privateLog);
  assert.equal(await (await fetch(`${baseURL}${previewLog.headers.get("x-wgse-full-log")}`)).text(), privateLog);
  assert.equal(await (await apiFetch(baseURL, logDownload)).text(), privateLog);
  const log = await apiFetch(baseURL, logDownload, { headers: { range: "bytes=1-2" } });
  assert.equal(log.status, 206);
  assert.equal(await log.text(), "np");
  assert.deepEqual(await (await apiFetch(baseURL, `${view}/save`, nativeOptions)).json(), { cancelled: true });
  savePath = path.join(tempRoot, "a saved report.html");
  assert.equal((await apiFetch(baseURL, `${view}/save`, nativeOptions)).status, 200);
  assert.equal(await readFile(savePath, "utf8"), report);
  // #2009 review: the native dialog already confirmed replacing an existing file.
  assert.equal((await apiFetch(baseURL, "/api/next/files/logs/qc/save", nativeOptions)).status, 200);
  assert.equal(await readFile(savePath, "utf8"), privateLog);
  assert.deepEqual((await readdir(tempRoot)).filter((name) => name.endsWith(".partial")), []);
  if (process.platform !== "win32") {
    const target = path.join(tempRoot, "kept.txt");
    await writeFile(target, "kept");
    savePath = path.join(tempRoot, "linked.log");
    await symlink(target, savePath);
    const refused = await apiFetch(baseURL, "/api/next/files/logs/qc/save", nativeOptions);
    assert.equal(refused.status, 409);
    assert.equal((await refused.json()).code, "save_destination_not_file");
    assert.equal(await readFile(target, "utf8"), "kept");
  }
  allowed = [];
  assert.equal((await fetch(`${baseURL}${url}`, { headers })).status, 403);
});

test("#2009: native file actions distinguish the actual peer, not forwarded or client hints", () => {
  function local(remoteAddress, localAddress = "127.0.0.1", host = "localhost:8788", extraHeaders = {}) {
    return isLocalDesktopRequest({
      socket: { remoteAddress, localAddress, localPort: 8788 },
      headers: { host, "x-wgse-remote": "false", ...extraHeaders },
    });
  }
  assert.equal(local("127.0.0.1"), true);
  assert.equal(local("::ffff:127.0.0.1", "::ffff:127.0.0.1"), true);
  assert.equal(local("::1", "::1", "[::1]:8788"), true);
  assert.equal(local("192.0.2.2", "127.0.0.1", "localhost:8788", { "x-forwarded-for": "127.0.0.1" }), false);
  assert.equal(local("127.0.0.1", "127.0.0.1", "review.test:8788"), false);
  // #2260: loopback reverse-proxy traffic carrying Forwarded or X-Forwarded-* headers is never local desktop.
  assert.equal(local("127.0.0.1", "127.0.0.1", "localhost:8788", { "x-forwarded-for": "127.0.0.1" }), false);
  assert.equal(local("127.0.0.1", "127.0.0.1", "127.0.0.1:8788", { "x-forwarded-proto": "https" }), false);
  assert.equal(local("127.0.0.1", "127.0.0.1", "127.0.0.1:8788", { "x-forwarded-host": "phone.test" }), false);
  assert.equal(local("127.0.0.1", "127.0.0.1", "127.0.0.1:8788", { forwarded: "for=192.0.2.9;proto=https" }), false);
});

test("#1993: Classic is the default and opting into Next serves the real template without changing consent", async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  const { baseURL, tempRoot, context } = await withTestServer(t, { manifest });
  assert.equal((await apiFetch(baseURL, "/api/ui-preference", { body: { ui: "next" } })).status, 404);
  const nextRoot = path.join(tempRoot, "next");
  await mkdir(nextRoot);
  await cp(new URL("../../next/index.html", import.meta.url), path.join(nextRoot, "index.html"));
  const launch = () => fetch(baseURL, { redirect: "manual" });
  assert.equal((await launch()).status, 200);
  assert.equal((await apiFetch(baseURL, "/api/ui-preference", { body: { ui: "next" }, headers: { "x-gfc-token": "" } })).status, 401);
  assert.equal((await apiFetch(baseURL, "/api/ui-preference", { body: { ui: "unknown" } })).status, 400);
  assert.equal((await apiFetch(baseURL, "/api/ui-preference", { body: { ui: "next" } })).status, 200);
  assert.equal((await launch()).headers.get("location"), "/next/");
  const next = await fetch(baseURL);
  assert.equal(next.status, 200);
  const html = await next.text();
  assert.match(html, /<div id="app">/);
  assert.ok(html.includes(`<meta name="gfc-api-token" content="${apiToken}">`));
  assert.equal((await fetch(`${baseURL}/classic/`)).status, 200);

  context.uiOverride = "classic";
  assert.equal((await launch()).status, 200);
  const saved = JSON.parse(await readFile(appSettingsPath(), "utf8"));
  assert.equal(saved.ui, "next", "A launch override never overwrites the saved setting");
  assert.equal(saved.networkConsent, "deferred");
});

async function bridgeServer(t, upstreamHandler) {
  const address = await mockJobServer(t, upstreamHandler);
  const app = await withTestServer(t, {
    manifest: { ...testManifest(), id: "wgs-extract" },
    jobServer: { address: async () => address, activeAddress: () => address, stop() {} },
  }, { fresh: true });
  return { ...app, address };
}

test("#1992: the Tools folder picker only resolves entries from the CLI's explicit allowed roots", async (t) => {
  const allowed = path.resolve("fixtures", "allowed");
  const root = createHash("sha256").update(allowed).digest("hex");
  const { baseURL } = await bridgeServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    const body = url.pathname === "/v1" ? { allowed_paths: [allowed] } : {
      entries: [
        { root, path: "sub/read.fq", name: "read.fq", kind: "FASTQ" },
        { root, path: "../outside.fq", name: "outside.fq", kind: "FASTQ" },
        { root: "unknown", path: "other.fq", name: "other.fq", kind: "FASTQ" },
      ], truncated: false,
    };
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(body));
  });
  const query = new URLSearchParams({ picker: "1", root, path: "sub" });
  const result = await apiFetch(baseURL, `/v1/browse?${query}`);
  assert.equal(result.status, 200);
  const listing = await result.json();
  assert.equal(listing.folder, path.join(allowed, "sub"));
  assert.deepEqual(listing.entries.map(({ absolute }) => absolute), [path.join(allowed, "sub", "read.fq")]);
});

test("#1992: tool readers reject naked paths, the wrong job, and a changed saved artifact", async (t) => {
  const temp = await mkdtemp(path.join(tmpdir(), "tool-reader-"));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const root = await realpath(temp);
  const artifact = path.join(root, "fixture_variants.tsv");
  const fixture = "chrom\tpos\nchr1\t2\n";
  await writeFile(artifact, fixture);
  const { baseURL } = await bridgeServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    const id = url.pathname.split("/").at(-1);
    const body = url.pathname === "/v1" ? { allowed_paths: [root] } : url.pathname === "/v1/variants" ? {
      rows: [{ chrom: "chr1", pos: 2 }],
    } : {
      id, op: id === "other" ? "info" : "vcf/export", status: "succeeded",
      result: { outputs: [{ path: artifact, exists: true, role: "variant_table", size_bytes: fixture.length }] },
    };
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(body));
  });
  const reader = "/v1/jobs/example/variants";
  assert.equal((await apiFetch(baseURL, `/v1/variants?${new URLSearchParams({ path: artifact })}`)).status, 404);
  assert.equal((await apiFetch(baseURL, `${reader}?path=arbitrary`)).status, 400);
  assert.equal((await apiFetch(baseURL, "/v1/jobs/other/variants")).status, 404);
  assert.deepEqual(await (await apiFetch(baseURL, reader)).json(), { rows: [{ chrom: "chr1", pos: 2 }] });
  await writeFile(artifact, "changed");
  assert.equal((await apiFetch(baseURL, reader)).status, 409);
});

test("#2062: a tool reader follows the recorded output-directory link only while its target matches", async (t) => {
  const temp = await mkdtemp(path.join(tmpdir(), "tool-reader-link-"));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const root = await realpath(temp);
  const saved = path.join(root, "saved");
  const replacement = path.join(root, "replacement");
  const alias = path.join(root, "chosen");
  const name = "fixture_personal_report.json";
  const canonical = path.join(saved, name);
  const bytes = "{}";
  await mkdir(saved);
  await mkdir(replacement);
  await writeFile(canonical, bytes);
  await writeFile(path.join(replacement, name), bytes);
  const linkType = process.platform === "win32" ? "junction" : "dir";
  await symlink(saved, alias, linkType);
  const { baseURL } = await bridgeServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    const body = url.pathname === "/v1" ? { allowed_paths: [root] } : url.pathname === "/v1/report" ? {
      sample: { name: url.searchParams.get("path") === canonical ? "Original sample" : "Unexpected file" },
    } : {
      id: "saved-report", op: "report", status: "succeeded", result: { outputs: [{
        path: path.join(alias, name), canonical_path: canonical, exists: true,
        role: "report_json", size_bytes: bytes.length,
      }] },
    };
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(body));
  });
  const reader = "/v1/jobs/saved-report/report";
  assert.deepEqual(await (await apiFetch(baseURL, reader)).json(), { sample: { name: "Original sample" } });
  await unlink(alias);
  await symlink(replacement, alias, linkType);
  assert.equal((await apiFetch(baseURL, reader)).status, 403);
});

test("#2053: the desktop forwards only the authenticated alternate-output route and keeps its job ID", async (t) => {
  const { baseURL } = await bridgeServer(t, async (request, response) => {
    const url = new URL(request.url, "http://localhost");
    const body = JSON.parse((await Array.fromAsync(request)).join(""));
    assert.deepEqual(body, { outdir: "/fixtures/alternate" });
    const preflight = url.search === "?check=1";
    response.writeHead(preflight ? 200 : 202, { "content-type": "application/json" })
      .end(JSON.stringify(preflight ? { ready: true } : { id: request.headers["x-wgse-job-id"] }));
  });
  const path = "/v1/jobs/original/alternate-output";
  const body = { outdir: "/fixtures/alternate" };
  assert.equal((await fetch(`${baseURL}${path}`, { method: "POST" })).status, 401);
  assert.equal((await apiFetch(baseURL, path)).status, 404);
  assert.equal((await apiFetch(baseURL, `${path}?network=full`, { body })).status, 400);
  assert.deepEqual(await (await apiFetch(baseURL, `${path}?check=1`, { body })).json(), { ready: true });
  const id = "33e44cbf-a797-4cca-9e05-04197e939ee5";
  const accepted = await apiFetch(baseURL, path, { body, headers: { "x-wgse-job-id": id } });
  assert.equal(accepted.status, 202);
  assert.deepEqual(await accepted.json(), { id });
});

test("#2375: desktop alternate output forwards only a well-formed online-only approval", async (t) => {
  const seen = [];
  const { baseURL } = await bridgeServer(t, (request, response) => {
    seen.push(new URL(request.url, "http://localhost").search);
    response.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ id: "alternate" }));
  });
  const path = "/v1/jobs/original/alternate-output";
  const body = { outdir: "/fixtures/alternate" };
  const headers = { "x-wgse-job-id": "33e44cbf-a797-4cca-9e05-04197e939ee5" };
  const digest = "c".repeat(64);
  for (const search of [`?online_only_digest=${digest}`, "?allow_online_only=1&online_only_digest=bad"]) {
    assert.equal((await apiFetch(baseURL, `${path}${search}`, { body, headers })).status, 400);
  }
  const approved = `?allow_online_only=1&online_only_digest=${digest}`;
  assert.equal((await apiFetch(baseURL, `${path}${approved}`, { body, headers })).status, 202);
  assert.deepEqual(seen, [approved]);
});

test("#1992: desktop reruns cannot forward old network permissions", async (t) => {
  const { baseURL, address } = await bridgeServer(t, (request, response, token) => {
    const url = new URL(request.url, "http://localhost");
    if (request.method !== "POST" || url.searchParams.get("offline") !== "1") {
      response.writeHead(500).end();
      return;
    }
    response.writeHead(202, { "content-type": "application/json", "x-private-token": token })
      .end(JSON.stringify({ id: "local-rerun" }));
  });
  const path = "/v1/jobs/offline/rerun";
  const rerun = () => apiFetch(baseURL, path, { body: { resume: false } });
  assert.equal((await rerun()).status, 503);
  address.offlineJobRerun = true;
  assert.equal((await apiFetch(baseURL, `${path}?download=1`, { body: { resume: false } })).status, 400);
  assert.equal((await apiFetch(baseURL, path, { body: { resume: false, network: "full" } })).status, 400);
  const accepted = await rerun();
  assert.equal(accepted.status, 202, "Offline works even before first-launch consent");
  assert.equal(accepted.headers.get("x-private-token"), null);
  assert.deepEqual(await accepted.json(), { id: "local-rerun" });
});

test("#2223: desktop rerun forwards allowOnlineOnly only when confirmed and propagates 409 file_online_only", async (t) => {
  const seen = [];
  const { baseURL, address } = await bridgeServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    seen.push(url.search);
    if (url.searchParams.get("allow_online_only") !== "1") {
      response.writeHead(409, { "content-type": "application/json" })
        .end(JSON.stringify({ error: { code: "file_online_only", message: "Make cloud.bam available on this device first." } }));
      return;
    }
    response.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ id: "cloud-rerun" }));
  });
  address.offlineJobRerun = true;
  const refused = await apiFetch(baseURL, "/v1/jobs/cloud-job/rerun", { body: { resume: false } });
  assert.equal(refused.status, 409);
  assert.equal((await refused.json()).error.code, "file_online_only");
  const confirmed = await apiFetch(baseURL, "/v1/jobs/cloud-job/rerun", { body: { resume: false, allowOnlineOnly: true } });
  assert.equal(confirmed.status, 202);
  assert.deepEqual(await confirmed.json(), { id: "cloud-rerun" });
  assert.deepEqual(seen, ["?offline=1", "?offline=1&allow_online_only=1"]);
});

test("#2516: guarded desktop rerun confirms the exact online-only list (#2375)", async (t) => {
  const shown = "a".repeat(64);
  const current = "b".repeat(64);
  const seen = [];
  const { baseURL, address } = await bridgeServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    if (request.method === "POST") seen.push(url.search);
    if (url.searchParams.get("online_only_digest") !== current) {
      response.writeHead(409, { "content-type": "application/json" }).end(JSON.stringify({
        error: { code: "file_online_only", message: "Make cloud.bam, cloud.bam.bai available on this device first." },
        online_only: { files: ["cloud.bam", "cloud.bam.bai"], digest: current },
      }));
      return;
    }
    response.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ id: "cloud-rerun" }));
  });
  address.offlineJobRerun = address.guardedJobRerun = true;
  const path = "/v1/jobs/cloud-job/rerun";
  const rerun = (body) => apiFetch(baseURL, path, { body: { resume: false, ...body } });
  for (const invalid of [{ onlineOnlyDigest: current }, { allowOnlineOnly: true, onlineOnlyDigest: "bad" }]) {
    assert.equal((await rerun(invalid)).status, 400);
  }
  const changed = await rerun({ allowOnlineOnly: true, onlineOnlyDigest: shown });
  assert.equal(changed.status, 409);
  assert.deepEqual((await changed.json()).online_only, { files: ["cloud.bam", "cloud.bam.bai"], digest: current });
  const approved = await rerun({ allowOnlineOnly: true, onlineOnlyDigest: current });
  assert.equal(approved.status, 202);
  assert.deepEqual(seen, [
    `?offline=1&allow_online_only=1&online_only_digest=${shown}`,
    `?offline=1&allow_online_only=1&online_only_digest=${current}`,
  ]);
});

test("#2524: public download resume discloses staged cloud files before asking for network consent", async (t) => {
  const digest = "f".repeat(64);
  const disclosure = {
    error: { code: "file_online_only", message: "Make staged.fa.gz available on this device first." },
    online_only: { files: ["staged.fa.gz"], digest },
  };
  const plan = {
    kind: "public-download", plan: "a".repeat(64), origins: ["https://public.example"],
    files: ["staged.fa.gz"], folders: ["/fixtures/cache"],
  };
  const { baseURL, address } = await bridgeServer(t, (request, response) => {
    const query = new URL(request.url, "http://localhost").searchParams;
    const approved = query.get("allow_online_only") === "1" && query.get("online_only_digest") === digest;
    if (request.method === "GET") {
      response.writeHead(approved ? 200 : 409, { "content-type": "application/json" })
        .end(JSON.stringify(approved ? plan : disclosure));
      return;
    }
    assert.ok(approved && query.get("plan") === plan.plan && query.get("download") === "1");
    response.writeHead(202, { "content-type": "application/json" }).end('{"id":"resumed"}');
  });
  address.offlineJobRerun = address.guardedJobRerun = true;
  const rerun = (options = {}) => apiFetch(baseURL, "/v1/jobs/download/rerun", { body: { resume: true, ...options } });
  await mkdir(path.dirname(appSettingsPath()), { recursive: true });
  await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "accepted", networkMode: "low" }));
  const denied = await rerun();
  assert.equal(denied.status, 409);
  assert.deepEqual(await denied.json(), disclosure);
  const cloud = { allowOnlineOnly: true, onlineOnlyDigest: digest };
  const review = await rerun(cloud);
  assert.equal(review.status, 409);
  const { consent } = await review.json();
  assert.deepEqual(consent.origins, plan.origins);
  assert.equal((await rerun({ ...cloud, approval: consent.approval })).status, 202);
});

test("#1992: public download resume needs fresh consent under current desktop settings", async (t) => {
  const plan = {
    kind: "public-download", plan: "a".repeat(64), origins: ["https://public.example"],
    files: ["reference.fa.gz"], folders: ["/fixtures/references"],
  };
  let submissions = 0;
  const { baseURL, address } = await bridgeServer(t, (request, response, token) => {
    const url = new URL(request.url, "http://localhost");
    if (request.method === "GET") {
      response.writeHead(200, { "content-type": "application/json", "x-private-token": token })
        .end(JSON.stringify({ ...plan, token: token }));
      return;
    }
    submissions += 1;
    const approvedLow = url.searchParams.get("network") === "low" && url.searchParams.get("allow_large_download") === "1";
    const accepted = approvedLow && url.searchParams.get("resume") === "1" &&
      url.searchParams.get("download") === "1" && url.searchParams.get("plan") === plan.plan;
    response.writeHead(accepted ? 202 : 500, { "content-type": "application/json" }).end('{"id":"resumed"}');
  });

  address.offlineJobRerun = address.guardedJobRerun = true;
  const rerun = (approval) => apiFetch(baseURL, "/v1/jobs/download/rerun", { body: { resume: true, approval } });
  const settings = async (mode) => {
    await mkdir(path.dirname(appSettingsPath()), { recursive: true });
    await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "accepted", networkMode: mode }));
  };

  assert.equal((await rerun()).status, 403, "Pending first-launch consent");
  await settings("automatic");
  const first = await rerun();
  assert.equal(first.status, 409);
  assert.equal(first.headers.get("x-private-token"), null);
  const firstBody = await first.text();
  assert.doesNotMatch(firstBody, new RegExp(address.token));
  const pending = JSON.parse(firstBody).consent;
  assert.deepEqual(pending.origins, plan.origins);
  assert.deepEqual(pending.files, plan.files);
  assert.deepEqual(pending.folders, plan.folders);

  const costProbe = Promise.withResolvers();
  t.after(costProbe.resolve);
  const probing = Promise.withResolvers();
  const detect = t.mock.method(systemNetworkCost, "detect", () => {
    probing.resolve();
    return costProbe.promise;
  });
  const confirming = rerun(pending.approval);
  await probing.promise;
  await settings("off");
  costProbe.resolve("unconstrained");
  const blocked = await confirming;
  detect.mock.restore();
  assert.equal(blocked.status, 403);
  assert.equal((await blocked.json()).consent.approval, undefined);
  await settings("low");
  assert.equal((await rerun(pending.approval)).status, 409);
  const consent = (await (await rerun()).json()).consent;
  assert.equal(consent.mode, "low");
  assert.equal(submissions, 0);
  assert.equal((await rerun(consent.approval)).status, 202);
  assert.equal((await rerun(consent.approval)).status, 409);
  assert.equal(submissions, 1, "Approval is single-use");
});

test("#2009: reviewing an analysis download needs a fresh, job-specific approval", async (t) => {
  const plan = {
    kind: "public-download", plan: "a".repeat(64), origins: ["https://public.example"],
    files: ["PGS000297.json"], folders: ["/fixtures/catalog"],
  };
  const posts = [];
  const { baseURL, address } = await bridgeServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    if (request.method === "GET") {
      response.writeHead(200, { "content-type": "application/json" })
        .end(JSON.stringify(url.searchParams.get("download") === "1" ? plan : { kind: "offline" }));
      return;
    }
    posts.push(url.searchParams);
    response.writeHead(202, { "content-type": "application/json" }).end('{"id":"retry"}');
  });
  address.offlineJobRerun = address.guardedJobRerun = true;
  await mkdir(path.dirname(appSettingsPath()), { recursive: true });
  await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "accepted", networkMode: "full" }));
  const retry = (id, approval) => apiFetch(baseURL, `/v1/jobs/${id}/rerun`, {
    body: { resume: false, review: true, approval },
  });
  const review = await retry("pgs");
  assert.equal(review.status, 409);
  const { consent } = await review.json();
  assert.deepEqual(consent.origins, plan.origins);
  assert.equal((await retry("other", consent.approval)).status, 409);
  assert.equal(posts.length, 0);
  const fresh = (await (await retry("pgs")).json()).consent;
  assert.equal((await retry("pgs", fresh.approval)).status, 202);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].get("download"), "1");
  assert.equal(posts[0].get("resume"), null);
  assert.equal(posts[0].get("plan"), plan.plan);
});

test("#1992: desktop Next authenticates catalog and job routes and refuses other writes", async (t) => {
  const upstreamRequests = [];
  const { baseURL, port, context, address } = await bridgeServer(t, (request, response, token) => {
    upstreamRequests.push({ headers: request.headers, route: request.url, method: request.method });
    response.writeHead(200, {
      "content-type": "application/json",
      "x-private-token": token,
      "set-cookie": `private=${token}`,
    });
    response.end('{"ok":true}');
  });

  assert.equal((await fetch(`${baseURL}/v1/ops`)).status, 401);
  assert.equal((await apiFetch(baseURL, "/v1/ops", { headers: { "x-gfc-token": address.token } })).status, 401);
  assert.equal((await apiFetch(baseURL, "/v1/ops", { headers: { origin: "http://other.invalid" } })).status, 403);
  context.hostnames = ["review.invalid"];
  assert.equal((await rawRequest(port, "/v1/ops", {
    method: "GET", headers: { host: `review.invalid:${port}`, "x-gfc-token": apiToken },
  })).status, 403);
  for (const [method, route, body] of [
    ["POST", "/v1/library", {}],
    ["DELETE", "/v1/library/register"],
    ["PATCH", `/v1/library/people/${"a".repeat(32)}`, {}],
    ["POST", "/v1/library/people/example", {}],
    ["GET", "/v1/library/people"],
    ["GET", "/v1/library/scan"],
    ["POST", "/v1/library/folder-scan", {}],
    ["GET", "/v1/library/scan/not-a-scan-id"],
    ["POST", `/v1/library/scan/${"d".repeat(32)}`, {}],
    ["POST", `/v1/library/files/${"a".repeat(64)}/remove`, {}],
    ["GET", "/v1/library/suggest"],
    ["GET", "/v1/jobs/job-1/rerun"],
    ["POST", "/v1/jobs/job-1/retry", {}],
    ["POST", "/v1/ops/call/small/../../library/register", {}],
    ["GET", "/v1/viewer-file"],
    ["GET", "/v1/library%2fregister"],
  ]) {
    const result = await rawRequest(port, route, {
      method, headers: { "x-gfc-token": apiToken, ...(body ? { "content-type": "application/json" } : {}) },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    assert.equal(result.status, 404, `${method} ${route}`);
  }
  assert.equal(upstreamRequests.length, 0);

  const routes = ["/v1/ops", "/v1/ops/call/small", "/v1/system", "/v1/library", "/v1/library?include_unlisted=1", "/v1/disks",
    "/v1/browse?root=demo&path=with+spaces", "/v1/jobs?detail=1", "/v1/jobs/job-1", "/v1/jobs/job-1/log?tail=25"];
  for (const route of routes) {
    const result = await apiFetch(baseURL, route, { headers: { authorization: "Bearer not-the-cli-token", cookie: "browser=value" } });
    assert.equal(result.status, 200, route);
    assert.equal(result.headers.get("set-cookie"), null);
    assert.equal(result.headers.get("x-private-token"), null);
    assert.equal(result.headers.get("cache-control"), "no-store");
    assert.deepEqual(await result.json(), { ok: true });
  }
  assert.deepEqual(upstreamRequests.map(({ route }) => route), routes);
  for (const { headers } of upstreamRequests) {
    assert.equal(headers.authorization, `Bearer ${address.token}`);
    assert.equal(headers["x-gfc-token"], undefined);
    assert.equal(headers.cookie, undefined);
  }
});

test("#1992: authenticated library edits forward confirmation and keep the CLI's stale response", async (t) => {
  const person = `/v1/library/people/${"a".repeat(32)}`;
  const visibility = `/v1/library/files/${"b".repeat(64)}/visibility`;
  const version = "c".repeat(64);
  const { baseURL } = await bridgeServer(t, async (request, response) => {
    let payload = "";
    for await (const chunk of request) payload += chunk;
    const body = payload ? JSON.parse(payload) : undefined;
    const stale = request.url === visibility && body?.version !== version;
    response.writeHead(stale ? 409 : 200, { "content-type": "application/json" });
    response.end(JSON.stringify(stale ? { error: { code: "library_changed" } } : { body }));
  });
  const edits = [
    [person, { version, name: "Example", note: "", first_tested: "2021" }],
    ["/v1/library/people", { version, name: "New person", relationship: "Sister", note: "" }],
    ["/v1/library/scan", { root: "root", path: "family" }],
    [`${person}/remove`, { version, confirmed: true }],
    [`${person}/primary`, { version, file_id: "b".repeat(64) }],
    [visibility, { version, confirmed: true, listed: false }],
    ["/v1/library/files/visibility", { version, confirmed: true, listed: false, file_ids: ["b".repeat(64)] }],
    ["/v1/library/files/origin", { version, file_ids: ["b".repeat(64)], origin: "generated" }],
    ["/v1/library/suggest", { root: "root", path: "example.vcf", id: "example" }],
  ];
  assert.equal((await fetch(`${baseURL}${person}`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(edits[0][1]),
  })).status, 401);
  for (const [route, body] of edits) {
    const result = await apiFetch(baseURL, route, { body });
    assert.equal(result.status, 200);
    assert.deepEqual((await result.json()).body, body);
  }
  assert.equal((await apiFetch(baseURL, `${person}/removable-outputs`)).status, 200);
  assert.equal((await apiFetch(baseURL, `${person}/removable-outputs?extra=1`)).status, 400);
  const stale = await apiFetch(baseURL, visibility, { body: { ...edits[3][1], version: "older" } });
  assert.equal(stale.status, 409);
  assert.equal((await stale.json()).error.code, "library_changed");
  assert.equal((await apiFetch(baseURL, "/v1/library/suggest?id=example", { method: "DELETE" })).status, 200);
  const deepScan = `/v1/library/scan/${"d".repeat(32)}`;
  assert.equal((await apiFetch(baseURL, deepScan)).status, 200);
  assert.equal((await apiFetch(baseURL, deepScan, { method: "DELETE" })).status, 200);
  assert.equal((await apiFetch(baseURL, `${deepScan}?extra=1`)).status, 400);
});

test("#2191: person photo routes enforce auth, image types, size limits, cache validators, and remote read-only", async (t) => {
  const personId = "a".repeat(32);
  const photoRoute = `/v1/library/people/${personId}/photo`;
  const remotePhotoRoute = `/api/next/people/${personId}/photo`;
  const png = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00]);
  const etag = '"photo-v1"';
  const uploaded = [];
  const { baseURL } = await bridgeServer(t, async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const raw = Buffer.concat(chunks);
    if (request.method === "GET" || request.method === "HEAD") {
      if (request.headers["if-none-match"] === etag) {
        // Deliberately include a bogus Content-Length: 0 from upstream to prove the bridge strips it on 304.
        response.writeHead(304, { etag, "last-modified": "Tue, 01 Dec 2026 00:00:00 GMT", "content-length": "0" }).end();
        return;
      }
      response.writeHead(200, {
        "content-type": "image/png",
        "content-length": String(png.length),
        etag,
        "last-modified": "Tue, 01 Dec 2026 00:00:00 GMT",
        "set-cookie": "should-never-leak=1",
      });
      response.end(request.method === "HEAD" ? undefined : png);
      return;
    }
    if (request.method === "POST") {
      uploaded.push({ type: request.headers["content-type"], bytes: raw });
      response.writeHead(200, { "content-type": "application/json" });
      response.end(JSON.stringify({ avatar: { path: "person_photo.png", mtime: 123, media_type: "image/png", etag: "photo-v1", removable: true } }));
      return;
    }
    if (request.method === "DELETE") {
      response.writeHead(200, { "content-type": "application/json" });
      response.end(JSON.stringify({ removed: true, avatar: null }));
      return;
    }
    response.writeHead(404).end();
  });

  // Unauthenticated requests are rejected with 401.
  assert.equal((await fetch(`${baseURL}${photoRoute}`)).status, 401);
  assert.equal((await fetch(`${baseURL}${remotePhotoRoute}`)).status, 401);

  // Authenticated GET streams image with nosniff, etag, and strips Set-Cookie.
  const fetched = await fetch(`${baseURL}${photoRoute}?v=1`, { headers: { "x-gfc-token": apiToken } });
  assert.equal(fetched.status, 200);
  assert.equal(fetched.headers.get("content-type"), "image/png");
  assert.equal(fetched.headers.get("x-content-type-options"), "nosniff");
  assert.equal(fetched.headers.get("etag"), etag);
  assert.equal(fetched.headers.get("set-cookie"), null);
  assert.deepEqual(Buffer.from(await fetched.arrayBuffer()), png);

  // Conditional GET/HEAD returns 304 and never forwards a bogus Content-Length (on local or remote routes).
  for (const route of [photoRoute, remotePhotoRoute]) {
    for (const method of ["GET", "HEAD"]) {
      const cached = await fetch(`${baseURL}${route}`, {
        method,
        headers: { "x-gfc-token": apiToken, "if-none-match": etag },
      });
      assert.equal(cached.status, 304);
      assert.equal(cached.headers.get("etag"), etag);
      assert.equal(cached.headers.get("content-length"), null);
      assert.equal(cached.headers.get("x-content-type-options"), "nosniff");
    }
  }

  // HEAD 200 forwards the representation Content-Length without a body.
  const head = await fetch(`${baseURL}${photoRoute}`, {
    method: "HEAD",
    headers: { "x-gfc-token": apiToken },
  });
  assert.equal(head.status, 200);
  assert.equal(head.headers.get("content-type"), "image/png");
  assert.equal(head.headers.get("content-length"), String(png.length));
  assert.equal((await head.arrayBuffer()).byteLength, 0);

  // Remote read-only route proxies GET and refuses POST/DELETE.
  const remoteGet = await fetch(`${baseURL}${remotePhotoRoute}?v=1`, { headers: { "x-gfc-token": apiToken } });
  assert.equal(remoteGet.status, 200);
  assert.equal(remoteGet.headers.get("content-type"), "image/png");
  assert.deepEqual(Buffer.from(await remoteGet.arrayBuffer()), png);
  const remoteDelete = await fetch(`${baseURL}${remotePhotoRoute}`, {
    method: "DELETE", headers: { "x-gfc-token": apiToken },
  });
  assert.equal(remoteDelete.status, 405);

  // SVG upload is refused with 415 before hitting the CLI server.
  const svgUpload = await fetch(`${baseURL}${photoRoute}`, {
    method: "POST",
    headers: { "x-gfc-token": apiToken, "content-type": "image/svg+xml" },
    body: "<svg/>",
  });
  assert.equal(svgUpload.status, 415);
  assert.equal(uploaded.length, 0);

  // Valid binary PNG upload forwards raw bytes and content-type.
  const okUpload = await fetch(`${baseURL}${photoRoute}`, {
    method: "POST",
    headers: { "x-gfc-token": apiToken, "content-type": "image/png" },
    body: png,
  });
  assert.equal(okUpload.status, 200);
  assert.equal((await okUpload.json()).avatar.path, "person_photo.png");
  assert.equal(uploaded.length, 1);
  assert.equal(uploaded[0].type, "image/png");
  assert.deepEqual(uploaded[0].bytes, png);

  // DELETE forwards to the CLI server.
  const deleted = await fetch(`${baseURL}${photoRoute}`, {
    method: "DELETE", headers: { "x-gfc-token": apiToken },
  });
  assert.equal(deleted.status, 200);
  assert.deepEqual(await deleted.json(), { removed: true, avatar: null });
});

test("#2218: person photo bridge enforces 20 MiB size limits and forwards thumbnail sizes", async (t) => {
  const personId = "d".repeat(32);
  const photoRoute = `/v1/library/people/${personId}/photo`;
  const remotePhotoRoute = `/api/next/people/${personId}/photo`;
  const maxBytes = 20 * 1024 * 1024;
  const pngHeader = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  const seenGets = [];
  const uploaded = [];

  const { baseURL } = await bridgeServer(t, async (request, response) => {
    if (request.method === "GET") {
      seenGets.push(request.url);
      const size = new URL(request.url, "http://upstream").searchParams.get("size");
      const etag = `"${"e".repeat(32)}-t${size}"`;
      if (request.headers["if-none-match"] === etag) {
        response.writeHead(304, { etag }).end();
        return;
      }
      response.writeHead(200, { "content-type": "image/png", "content-length": String(pngHeader.length), etag });
      response.end(pngHeader);
      return;
    }
    if (request.method === "POST") {
      let total = 0;
      let head = Buffer.alloc(0);
      for await (const chunk of request) {
        const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        if (head.length < pngHeader.length) {
          head = Buffer.concat([head, buf]).subarray(0, pngHeader.length);
        }
        total += buf.length;
      }
      uploaded.push({ type: request.headers["content-type"], size: total, head });
      response.writeHead(200, { "content-type": "application/json" });
      response.end(JSON.stringify({ avatar: { path: "person_photo.png", mtime: 456, media_type: "image/png", etag: "exact-limit", removable: true } }));
      return;
    }
    response.writeHead(404).end();
  });

  // Allowlisted thumbnail sizes forward on both local and remote photo routes.
  for (const route of [`${photoRoute}?size=64&v=1`, `${photoRoute}?size=256`, `${remotePhotoRoute}?size=64&v=1`, `${remotePhotoRoute}?size=256`]) {
    const res = await fetch(`${baseURL}${route}`, { headers: { "x-gfc-token": apiToken } });
    assert.equal(res.status, 200);
    await res.arrayBuffer();
  }
  assert.deepEqual(seenGets, [
    `${photoRoute}?size=64&v=1`,
    `${photoRoute}?size=256`,
    `${photoRoute}?v=1&size=64`,
    `${photoRoute}?size=256`,
  ]);

  // Both bridges let the browser cache revalidate thumbnails by ETag instead of re-downloading them.
  for (const route of [`${photoRoute}?size=64&v=1`, `${remotePhotoRoute}?size=64&v=1`]) {
    const res = await fetch(`${baseURL}${route}`, { headers: { "x-gfc-token": apiToken } });
    assert.equal(res.status, 200);
    assert.equal(res.headers.get("cache-control"), "private, no-cache");
    const etag = res.headers.get("etag");
    assert.equal(etag, `"${"e".repeat(32)}-t64"`);
    await res.arrayBuffer();
    const revalidated = await fetch(`${baseURL}${route}`, { headers: { "x-gfc-token": apiToken, "if-none-match": etag } });
    assert.equal(revalidated.status, 304);
    assert.equal(revalidated.headers.get("etag"), etag);
  }

  // Helper for raw HTTP requests with explicit Content-Length or chunked streaming.
  const sendUpload = (headers, writeBody) => new Promise((resolve, reject) => {
    let settled = false;
    const settle = (fn, value) => {
      if (settled) return;
      settled = true;
      fn(value);
    };
    let responseStatus;
    const chunks = [];
    const finishResponse = () => {
      req.destroy();
      const raw = Buffer.concat(chunks).toString("utf8");
      let parsed = null;
      if (raw) {
        try {
          parsed = JSON.parse(raw);
        } catch (error) {
          settle(reject, error);
          return;
        }
      }
      settle(resolve, { status: responseStatus, json: parsed });
    };
    const req = httpRequest(`${baseURL}${photoRoute}`, {
      agent: false,
      method: "POST",
      headers: { "x-gfc-token": apiToken, "content-type": "image/png", ...headers },
    }, (res) => {
      responseStatus = res.statusCode;
      res.on("data", (c) => chunks.push(c));
      res.on("end", finishResponse);
      res.on("close", () => {
        if (!settled) {
          if (responseStatus !== undefined && chunks.length > 0) finishResponse();
          else settle(reject, new Error(`Upload response closed before completing (status ${responseStatus ?? "none"})`));
        }
      });
      res.on("error", (err) => {
        if (responseStatus !== undefined && chunks.length > 0 && (err.code === "ECONNRESET" || err.code === "EPIPE")) {
          finishResponse();
        } else {
          settle(reject, err);
        }
      });
    });
    t.after(() => req.destroy());
    req.setTimeout(15_000, () => req.destroy(new Error("Upload request timed out")));
    req.on("error", (err) => {
      // Server closing early after sending 413 may raise ECONNRESET/EPIPE on the writer;
      // resolve if the response already arrived, otherwise settle on close so Windows TCP RST cannot hang.
      if (err.code === "ECONNRESET" || err.code === "EPIPE") {
        if (responseStatus !== undefined && chunks.length > 0) {
          finishResponse();
          return;
        }
        if (req.closed || req.destroyed) {
          settle(reject, err);
          return;
        }
        req.once("close", () => {
          if (!settled) settle(reject, err);
        });
        return;
      }
      settle(reject, err);
    });
    writeBody(req);
  });

  // 1. Oversized Content-Length is rejected immediately with 413/too_large and zero upstream uploads.
  const overHeader = await sendUpload({ "content-length": String(maxBytes + 1) }, (req) => {
    req.flushHeaders();
  });
  assert.equal(overHeader.status, 413);
  assert.equal(overHeader.json?.error?.code, "too_large");
  assert.equal(uploaded.length, 0);

  // 2. Oversized chunked upload (no Content-Length) is rejected with 413/too_large and zero upstream uploads.
  const oneMiB = Buffer.alloc(1024 * 1024, 0x41);
  const overChunked = await sendUpload({ "transfer-encoding": "chunked" }, (req) => {
    let sent = 0;
    const pump = () => {
      while (!req.destroyed && !req.res && sent <= maxBytes) {
        const chunk = sent === 0 ? pngHeader : oneMiB;
        sent += chunk.length;
        if (!req.write(chunk)) {
          req.once("drain", pump);
          return;
        }
      }
      if (!req.destroyed && !req.res) req.end();
    };
    pump();
  });
  assert.equal(overChunked.status, 413);
  assert.equal(overChunked.json?.error?.code, "too_large");
  assert.equal(uploaded.length, 0);

  // 3. Exactly-at-limit (20 MiB) PNG upload succeeds and reaches upstream intact.
  const exactRes = await sendUpload({ "content-length": String(maxBytes) }, (req) => {
    const firstChunk = Buffer.alloc(1024 * 1024, 0);
    pngHeader.copy(firstChunk);
    let remaining = maxBytes;
    const pump = () => {
      while (!req.destroyed && remaining > 0) {
        const chunk = remaining === maxBytes ? firstChunk : oneMiB;
        remaining -= chunk.length;
        if (!req.write(chunk)) {
          req.once("drain", pump);
          return;
        }
      }
      if (!req.destroyed) req.end();
    };
    pump();
  });
  assert.equal(exactRes.status, 200);
  assert.equal(exactRes.json?.avatar?.etag, "exact-limit");
  assert.equal(uploaded.length, 1);
  assert.equal(uploaded[0].type, "image/png");
  assert.equal(uploaded[0].size, maxBytes);
  assert.deepEqual(uploaded[0].head, pngHeader);
});

test("#2191: remote photo route bounds only response headers by timeout and streams slow bodies completely", async (t) => {
  const personId = "b".repeat(32);
  const remotePhotoRoute = `/api/next/people/${personId}/photo`;
  const part1 = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  const part2 = Buffer.from("rest-of-photo-stream");
  const full = Buffer.concat([part1, part2]);
  const realTimeout = AbortSignal.timeout.bind(AbortSignal);
  t.mock.method(AbortSignal, "timeout", (ms) => realTimeout(ms === 15_000 ? 100 : ms));

  const { baseURL } = await bridgeServer(t, async (request, response) => {
    const query = new URL(request.url ?? "/", "http://127.0.0.1").searchParams;
    if (query.get("v") === "stall-headers") {
      const timer = setTimeout(() => {
        if (!response.writableEnded) {
          response.writeHead(200, { "content-type": "image/png" }).end(full);
        }
      }, 400);
      response.once("close", () => clearTimeout(timer));
      return;
    }
    response.writeHead(200, {
      "content-type": "image/png",
      "content-length": String(full.length),
    });
    response.write(part1);
    const timer = setTimeout(() => {
      if (!response.writableEnded) response.end(part2);
    }, 250);
    response.once("close", () => clearTimeout(timer));
  });

  // Headers arrive quickly; body finishes well after the 100 ms header timeout without truncation.
  const slowBody = await fetch(`${baseURL}${remotePhotoRoute}?v=slow-body`, {
    headers: { "x-gfc-token": apiToken },
  });
  assert.equal(slowBody.status, 200);
  assert.equal(slowBody.headers.get("content-type"), "image/png");
  assert.deepEqual(Buffer.from(await slowBody.arrayBuffer()), full);

  // Stalling before headers still times out to 502.
  const stalled = await fetch(`${baseURL}${remotePhotoRoute}?v=stall-headers`, {
    headers: { "x-gfc-token": apiToken },
  });
  assert.equal(stalled.status, 502);
});

test("#2191: person photo bridge rejects disallowed upstream 200 Content-Types with 502", async (t) => {
  const personId = "c".repeat(32);
  const photoRoute = `/v1/library/people/${personId}/photo`;
  const remotePhotoRoute = `/api/next/people/${personId}/photo`;
  let upstreamType = "image/svg+xml";
  let upstreamBody = "<svg><script>alert(1)</script></svg>";

  const { baseURL } = await bridgeServer(t, async (_request, response) => {
    response.writeHead(200, {
      "content-type": upstreamType,
      "content-length": String(Buffer.byteLength(upstreamBody)),
    });
    response.end(upstreamBody);
  });

  for (const [contentType, payload] of [
    ["image/svg+xml", "<svg><script>alert(1)</script></svg>"],
    ["text/html; charset=utf-8", "<html><script>alert(1)</script></html>"],
  ]) {
    upstreamType = contentType;
    upstreamBody = payload;
    for (const route of [photoRoute, remotePhotoRoute]) {
      const response = await fetch(`${baseURL}${route}`, {
        headers: { "x-gfc-token": apiToken },
      });
      assert.equal(response.status, 502);
      const body = await response.text();
      assert.doesNotMatch(body, /<svg|<html|alert\(1\)/);
    }
  }
});

test("#1992: Next submissions stay offline before consent and keep CLI path and destructive decisions", async (t) => {
  const submissions = [];
  const { baseURL, address } = await bridgeServer(t, async (request, response, token) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = Buffer.concat(chunks).toString();
    submissions.push({
      route: request.url, body: body && JSON.parse(body), wire: body,
      id: request.headers["x-wgse-job-id"], origin: request.headers["x-wgse-origin"],
    });
    if (request.url === "/v1/ops") {
      response.writeHead(302, { location: `/v1/jobs?token=${token}` }).end();
    } else {
      const error = request.url.endsWith("/unindex") ? "destructive" : request.url.startsWith("/v1/library/register") ? "path_not_allowed" : null;
      response.writeHead(error ? 403 : 202, { "content-type": "application/json" });
      response.end(JSON.stringify(error ? { error: { code: error } } : { id: "job-1" }));
    }
  });
  const id = "b88856fa-8b78-43c2-908d-ee0ee84dc4a2";
  const origin = encodeURIComponent(JSON.stringify({ surface: "person", people: ["Example Person"] }));
  assert.equal((await apiFetch(baseURL, "/v1/ops/health/panel/bed?wait=1", {
    body: '{"input":"/sample.bam","network":"full","seed":9007199254740993}',
    headers: { "x-wgse-job-id": id, "x-wgse-origin": origin },
  })).status, 202);
  const estimate = { op: "call/small", params: { input: "/sample.bam", network: "full" } };
  assert.equal((await apiFetch(baseURL, "/v1/estimate", { body: estimate })).status, 202);
  for (const [route, body, code] of [
    ["/v1/ops/reads/unindex", { input: "/sample.bam" }, "destructive"],
    ["/v1/library/register", { root: "demo", path: "../sample.bam", name: "Example" }, "path_not_allowed"],
  ]) {
    const result = await apiFetch(baseURL, route, { body });
    assert.equal(result.status, 403);
    assert.equal((await result.json()).error.code, code);
  }
  assert.equal((await apiFetch(baseURL, "/v1/jobs/job-1", { method: "DELETE" })).status, 202);
  assert.equal(submissions[0].route, "/v1/ops/health/panel/bed?wait=1");
  assert.equal(submissions[0].id, id);
  assert.equal(submissions[0].origin, origin);
  assert.equal(submissions[0].body.network, "off");
  assert.match(submissions[0].wire, /"seed":9007199254740993\b/);
  assert.deepEqual(submissions[1].body, { ...estimate, params: { ...estimate.params, network: "off" } });
  assert.equal(submissions[1].route, "/v1/estimate?check_dependencies=1");
  const refusedRedirect = await apiFetch(baseURL, "/v1/ops");
  assert.equal(refusedRedirect.status, 502);
  assert.equal(refusedRedirect.headers.get("location"), null);
  assert.equal((await refusedRedirect.json()).error.code, "job_server_unavailable");
  address.url = address.url.replace("127.0.0.1", "localhost");
  assert.equal((await apiFetch(baseURL, "/v1/ops")).status, 502);
  assert.equal(submissions.length, 6);
});

test("#1992: Next leaves the conversion move opt-in and confirmation with the CLI", async (t) => {
  let allowed = false;
  const { baseURL } = await bridgeServer(t, async (request, response) => {
    let raw = "";
    for await (const chunk of request) raw += chunk;
    const body = raw && JSON.parse(raw);
    response.setHeader("content-type", "application/json");
    if (request.method === "GET") {
      return response.end(JSON.stringify({ destructive_allowed: allowed }));
    }
    if (body.network !== "off") {
      return response.writeHead(500).end("{}");
    }
    if (request.url.endsWith("/verify-conversion")) {
      if (body.conversion_job_id !== "conversion-1") return response.writeHead(400).end("{}");
    } else {
      if (!allowed) return response.writeHead(403).end('{"error":{"code":"destructive"}}');
      if (body.confirmed !== true || body.verification_job_id !== "verification-1") {
        return response.writeHead(400).end('{"error":{"code":"confirmation_required"}}');
      }
    }
    return response.writeHead(202).end(JSON.stringify({ id: request.headers["x-wgse-job-id"] }));
  });
  const verify = "/v1/ops/bam/verify-conversion";
  const move = "/v1/ops/bam/remove-source";
  const headers = { "x-wgse-job-id": "b88856fa-8b78-43c2-908d-ee0ee84dc4a2" };
  assert.equal((await apiFetch(baseURL, verify, { body: { conversion_job_id: "conversion-1" }, headers })).status, 202);
  assert.equal((await (await apiFetch(baseURL, move)).json()).destructive_allowed, false);
  const request = (confirmed) => apiFetch(baseURL, move, { body: { verification_job_id: "verification-1", confirmed }, headers });
  const blocked = await request(true);
  assert.equal(blocked.status, 403);
  assert.equal((await blocked.json()).error.code, "destructive");
  allowed = true;
  assert.equal((await request(false)).status, 400);
  const accepted = await request(true);
  assert.equal(accepted.status, 202);
  assert.equal((await accepted.json()).id, headers["x-wgse-job-id"]);
});

test("#1992: Next receives job events before EOF and closes the upstream after disconnect", { timeout: 5_000 }, async (t) => {
  const closed = Promise.withResolvers();
  const progress = 'id: 5\nevent: progress\ndata: {"fraction":0.5}\n\n';
  const { baseURL } = await bridgeServer(t, (request, response) => {
    if (request.headers["last-event-id"] !== "4") {
      response.writeHead(403, { "content-type": "application/json" }).end("{}");
      return;
    }
    response.once("close", closed.resolve);
    response.writeHead(200, { "content-type": "text/event-stream" });
    response.write(progress);
  });
  const connection = new AbortController();
  t.after(() => connection.abort());
  const events = await fetch(`${baseURL}/v1/jobs/job-1/events`, {
    signal: connection.signal, headers: { "x-gfc-token": apiToken, "last-event-id": "4" },
  });
  assert.equal(events.headers.get("content-type"), "text/event-stream");
  const reader = events.body.pipeThrough(new TextDecoderStream()).getReader();
  let received = "";
  while (received.length < progress.length) {
    const chunk = await reader.read();
    assert.equal(chunk.done, false);
    received += chunk.value;
  }
  assert.equal(received, progress);
  connection.abort();
  await closed.promise;
});

test("#1999: the desktop confirms a reference entry before requesting offline removal", async (t) => {
  const expected = "a".repeat(64);
  const library = path.resolve("reference-fixture");
  const status = {
    referenceLibrary: { path: library, exists: true }, referenceGenomeLibrary: { available: true },
    genomes: [], annotations: {}, vepCache: { versions: [] },
  };
  const listing = { genomes: [{ code: "hs38", removal_token: expected }] };
  const details = new Map([
    ["ref/status", status], ["ref/library-list", listing], ["ref/library-delete", { bytes_freed: 24 }],
  ]);
  const deleted = [];
  const resourceJobs = [];
  const address = await mockJobServer(t, async (request, response) => {
    const url = new URL(request.url, "http://localhost");
    if (request.method === "POST") {
      const operation = url.pathname.split("/ops/")[1];
      const chunks = [];
      for await (const chunk of request) chunks.push(chunk);
      const params = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      // Contract: reference checks and removal must never fetch public data.
      assert.equal(params.network, "off");
      if (operation === "ref/status") assert.equal(params.inventory_only, true);
      if (operation === "ref/library-list" && !status.referenceGenomeLibrary.available) assert.equal(params.catalog_only, true);
      if (operation === "ref/library-delete") deleted.push(params);
      if (operation === "ref/cytobands") resourceJobs.push(params);
      const id = operation === "ref/library-delete" ? "delete" : operation.split("/").at(-1);
      return response.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ id, status: "running" }));
    }
    if (url.pathname.endsWith("/events")) {
      return response.writeHead(200, { "content-type": "text/event-stream" }).end('data: {"status":"succeeded"}\n\n');
    }
    const id = url.pathname.split("/").at(-1);
    const result = details.get(id === "delete" ? "ref/library-delete" : `ref/${id}`);
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ id, status: "succeeded", result: { details: result } }));
  });
  address.referenceRemoval = false;
  const manifest = { ...testManifest(), id: "wgs-extract" };
  const { baseURL } = await withTestServer(t, { manifest, jobServer: { address: () => Promise.resolve(address) } }, { fresh: true });
  const { removalAllowed, listing: inventory } = await (await apiFetch(baseURL, "/api/next/references", { body: {} })).json();
  assert.equal(removalAllowed, false);
  assert.equal(inventory.genomes[0].removal_token, expected);
  const submit = (body) => apiFetch(baseURL, "/api/next/references/remove", { body });
  const selection = { genome: "hs38", library, expected };
  assert.equal((await submit({ ...selection, confirmed: true })).status, 403);
  address.referenceRemoval = true;
  assert.equal((await submit(selection)).status, 400);
  assert.equal((await submit({ ...selection, library: "stale", confirmed: true })).status, 409);
  assert.equal(deleted.length, 0);
  const removed = await submit({ ...selection, confirmed: true });
  assert.equal(removed.status, 200);
  assert.equal((await removed.json()).bytes_freed, 24);
  assert.equal(deleted.length, 1);
  assert.equal(deleted[0].expected, expected);

  const resource = { resource: "cytobands", action: "remove", expected: library, options: { build: "hg19" } };
  const manage = (body) => apiFetch(baseURL, "/api/next/references/resource", { body });
  assert.equal((await manage({ ...resource, confirmed: true })).status, 403);
  address.destructiveAllowed = true;
  assert.equal((await manage(resource)).status, 400);
  assert.equal((await manage({ ...resource, confirmed: true, expected: "stale" })).status, 409);
  assert.equal(resourceJobs.length, 0);
  const started = await manage({ ...resource, confirmed: true });
  assert.equal(started.status, 200);
  assert.equal((await started.json()).job.id, "cytobands");
  assert.equal(resourceJobs[0].build, "hg19");
  assert.equal(resourceJobs[0].delete, true);

  status.referenceGenomeLibrary.available = false;
  const disconnected = await apiFetch(baseURL, "/api/next/references", { body: {} });
  assert.equal(disconnected.status, 200);
  assert.equal((await disconnected.json()).removalAllowed, false);
});

test("#2194: annotation, ancestry and bootstrap resource actions validate builds, start verify jobs without waiting and scope gnomAD removal by release", async (t) => {
  const library = path.resolve("reference-fixture");
  const status = {
    referenceLibrary: { path: library, exists: true }, referenceGenomeLibrary: { available: true },
    genomes: [], annotations: {}, vepCache: { versions: [] },
  };
  const verified = [];
  const startedJobs = [];
  let followedSlowVerify = false;
  let verifySeq = 0;
  const address = await mockJobServer(t, async (request, response) => {
    const url = new URL(request.url, "http://localhost");
    if (request.method === "POST") {
      const operation = url.pathname.split("/ops/")[1];
      const chunks = [];
      for await (const chunk of request) chunks.push(chunk);
      const params = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      assert.equal(params.network, "off");
      if (operation === "ref/status" && params.verify_resource) {
        const entry = { resource: params.verify_resource, build: params.resource_build };
        if (params.resource_release !== undefined) entry.release = params.resource_release;
        verified.push(entry);
        const id = `verify-${++verifySeq}`;
        return response.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ id, status: "running" }));
      }
      if (operation !== "ref/status") startedJobs.push({ operation, params });
      const id = operation.split("/").at(-1);
      return response.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ id, status: "running" }));
    }
    if (url.pathname.includes("/verify-")) {
      // Simulate a slow multi-minute verify (e.g. 85 GB CADD): stream never finishes.
      followedSlowVerify = true;
      if (url.pathname.endsWith("/events")) {
        response.writeHead(200, { "content-type": "text/event-stream" });
        response.write(": running\n\n");
        return;
      }
      return response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ id: "verify", status: "running" }));
    }
    if (url.pathname.endsWith("/events")) {
      return response.writeHead(200, { "content-type": "text/event-stream" }).end('data: {"status":"succeeded"}\n\n');
    }
    const id = url.pathname.split("/").at(-1);
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ id, status: "succeeded", result: { details: status } }));
  });
  address.destructiveAllowed = true;
  const manifest = { ...testManifest(), id: "wgs-extract" };
  const { baseURL } = await withTestServer(t, { manifest, jobServer: { address: () => Promise.resolve(address) } }, { fresh: true });
  const manage = (body) => apiFetch(baseURL, "/api/next/references/resource", { body });

  // Bootstrap supports verify only, never remove. Verify starts a job immediately without waiting.
  assert.equal((await manage({ resource: "bootstrap", action: "remove", expected: library, confirmed: true })).status, 400);
  const bootstrapVerify = await manage({ resource: "bootstrap", action: "verify", expected: library });
  assert.equal(bootstrapVerify.status, 200);
  assert.equal((await bootstrapVerify.json()).job.id, "verify-1");

  // Per-build annotation resources require an explicit build choice.
  assert.equal((await manage({ resource: "cadd", action: "verify", expected: library })).status, 400);
  assert.equal((await manage({ resource: "gerp", action: "remove", expected: library, confirmed: true })).status, 400);
  const caddVerify = await manage({ resource: "cadd", action: "verify", expected: library, options: { build: "hg38" } });
  assert.equal(caddVerify.status, 200);
  assert.equal((await caddVerify.json()).job.id, "verify-2");
  const caddRemove = await manage({ resource: "cadd", action: "remove", expected: library, confirmed: true, options: { build: "hg19" } });
  assert.equal(caddRemove.status, 200);
  assert.equal((await caddRemove.json()).job.id, "cadd");

  // gnomAD verify and removal both require and forward an explicit release.
  assert.equal((await manage({ resource: "gnomad", action: "verify", expected: library, options: { build: "hg38" } })).status, 400);
  assert.equal((await manage({ resource: "gnomad", action: "verify", expected: library, options: { build: "hg19", release: "4.1" } })).status, 400);
  assert.equal((await manage({ resource: "gnomad", action: "verify", expected: library, options: { build: "hg38", release: "9.9" } })).status, 400);
  const gnomad211Verify = await manage({ resource: "gnomad", action: "verify", expected: library, options: { build: "hg38", release: "2.1.1" } });
  assert.equal(gnomad211Verify.status, 200);
  assert.equal((await gnomad211Verify.json()).job.id, "verify-3");
  const gnomad41Verify = await manage({ resource: "gnomad", action: "verify", expected: library, options: { build: "hg38", release: "4.1" } });
  assert.equal(gnomad41Verify.status, 200);
  assert.equal((await gnomad41Verify.json()).job.id, "verify-4");
  assert.equal((await manage({ resource: "gnomad", action: "remove", expected: library, confirmed: true })).status, 400);
  assert.equal((await manage({ resource: "gnomad", action: "remove", expected: library, confirmed: true, options: { release: "9.9" } })).status, 400);
  const gnomad41Remove = await manage({ resource: "gnomad", action: "remove", expected: library, confirmed: true, options: { release: "4.1" } });
  assert.equal(gnomad41Remove.status, 200);
  assert.equal((await gnomad41Remove.json()).job.id, "gnomad");
  const gnomad211Remove = await manage({ resource: "gnomad", action: "remove", expected: library, confirmed: true, options: { release: "2.1.1" } });
  assert.equal(gnomad211Remove.status, 200);
  assert.equal((await gnomad211Remove.json()).job.id, "gnomad");

  // Multi-build and shared resources verify (as async job) and remove cleanly.
  const clinvarVerify = await manage({ resource: "clinvar", action: "verify", expected: library, options: { build: "hg38" } });
  assert.equal(clinvarVerify.status, 200);
  assert.equal((await clinvarVerify.json()).job.id, "verify-5");
  const ancestryRemove = await manage({ resource: "ancestry", action: "remove", expected: library, confirmed: true });
  assert.equal(ancestryRemove.status, 200);
  assert.equal((await ancestryRemove.json()).job.id, "ancestry");

  assert.equal(followedSlowVerify, false);
  assert.deepEqual(verified, [
    { resource: "bootstrap", build: "hg38" },
    { resource: "cadd", build: "hg38" },
    { resource: "gnomad", build: "hg38", release: "2.1.1" },
    { resource: "gnomad", build: "hg38", release: "4.1" },
    { resource: "clinvar", build: "hg38" },
  ]);
  assert.deepEqual(startedJobs, [
    { operation: "ref/cadd", params: { ref: library, build: "hg19", delete: true, network: "off" } },
    { operation: "ref/gnomad", params: { ref: library, release: "4.1", delete: true, network: "off" } },
    { operation: "ref/gnomad", params: { ref: library, release: "2.1.1", delete: true, network: "off" } },
    { operation: "ref/ancestry", params: { ref: library, delete: true, network: "off" } },
  ]);
});

test("#1992: Next setup stays offline before consent and settings write only selected TOML fields", async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  const control = manifest.pages[0].sections[0].controls[1];
  control.id = "wgs_settings";
  control.configFile.previousPaths = ["{{bundleWorkspace}}/settings/config.toml"];
  control.settings[0].value = 4;
  control.settings.push(
    { id: "output_directory", kind: "path" },
    { id: "temp_directory", kind: "path" },
    { id: "mygenomes_library", kind: "path", moveContents: true },
    { id: "atomic_outputs", kind: "toggle", value: false },
    { id: "keep_awake", kind: "toggle", value: false },
  );
  const { baseURL, tempRoot, calls } = await withTestServer(t, { manifest }, { fresh: true });
  const config = path.join(tempRoot, "config.toml");
  await mkdir(path.join(tempRoot, "settings"));
  await writeFile(path.join(tempRoot, "settings", "config.toml"), "threads = 4\nkeep_awake = true\n");
  const read = () => apiFetch(baseURL, "/api/next/settings", { body: {} });
  const initial = await (await read()).json();
  assert.equal(initial.network.consent, "pending");
  assert.equal(initial.path, config);
  assert.equal(initial.values.keep_awake, true);
  assert.equal(initial.colorTheme, "system");
  await apiFetch(baseURL, "/api/state/save", { body: { bundleGeneration: 0, state: { colorTheme: "dark" } } });
  assert.equal((await (await read()).json()).colorTheme, "dark", "Next reads the theme Classic and Next share.");
  const setup = "/api/setup/stream";
  const summary = await (await apiFetch(baseURL, "/api/next/setup", { body: {} })).json();
  assert.equal(summary.revision, 0);
  assert.equal(summary.steps[0].id, "node");
  assert.equal((await apiFetch(baseURL, setup, { body: { allowLargeDownload: true } })).status, 403);
  assert.equal(calls.runProcess.length, 0);

  await apiFetch(baseURL, "/api/network-settings", { body: { consent: "deferred", mode: "off" } });
  const offline = (await (await read()).json()).network;
  assert.equal(offline.consent, "deferred");
  assert.equal(offline.mode, "off");
  assert.equal(offline.allowUpdateChecks, false);
  const save = (values, { path, target } = initial) => apiFetch(baseURL, "/api/next/settings/save", { body: { path, target, values } });
  assert.equal((await save({ threads: 2 })).status, 400);
  const alternate = path.join(tempRoot, "alternate.toml");
  const original = await readFile(config, "utf8");
  await writeFile(alternate, "threads = 8\nkeep_awake = false\n");
  const selectConfig = (target) => apiFetch(baseURL, "/api/state/save", { body: { bundleGeneration: 0, state: { configFilePaths: { wgs_settings: target } } } });
  assert.equal((await selectConfig(alternate)).status, 200);
  assert.equal((await save({ keep_awake: true })).status, 409);
  assert.equal(await readFile(config, "utf8"), original);
  assert.equal(await readFile(alternate, "utf8"), "threads = 8\nkeep_awake = false\n");
  const refreshed = await (await read()).json();
  assert.equal(refreshed.path, alternate);
  const saved = await save({ keep_awake: true }, refreshed);
  assert.equal(saved.status, 200);
  assert.equal((await saved.json()).values.keep_awake, true);
  assert.equal((await (await read()).json()).values.keep_awake, true);
  assert.match(await readFile(alternate, "utf8"), /threads = 8/);
  const friendlyTemp = `${process.platform === "win32" ? "%USERPROFILE%" : "~"}/example-work`;
  const paths = await save({ temp_directory: friendlyTemp }, refreshed);
  assert.equal((await paths.json()).values.temp_directory, "{{bundleWorkspace}}/example-work");
  assert.doesNotMatch(await readFile(alternate, "utf8"), /~\/|%USERPROFILE%/);
  const library = (value) => apiFetch(baseURL, "/api/next/settings/save", { body: {
    path: refreshed.path, target: refreshed.target, values: { mygenomes_library: value, atomic_outputs: true },
    expected: { mygenomes_library: "" },
  } });
  assert.equal((await library("{{bundleWorkspace}}/My Genomes")).status, 200);
  assert.equal((await library("{{bundleWorkspace}}/stale")).status, 409);
  const persisted = parseToml(await readFile(alternate, "utf8"));
  assert.equal(persisted.mygenomes_library, path.join(tempRoot, "My Genomes"));
  assert.equal(persisted.atomic_outputs, true);

  await apiFetch(baseURL, "/api/network-settings", { body: { mode: "low" } });
  assert.equal((await apiFetch(baseURL, setup, { body: {} })).status, 403);
  assert.equal(calls.runProcess.length, 0);
  const install = await apiFetch(baseURL, setup, { body: { allowLargeDownload: true, persistResult: true } });
  assert.equal((await readNDJSON(install)).at(-1).result.status, "ok");
  assert.equal((await (await apiFetch(baseURL, "/api/next/setup", { body: {} })).json()).lastRun, "ok");
});

test("#2009: Next storage reports saved folder sizes and placement without probing a requested path", async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  const control = manifest.pages[0].sections[0].controls[1];
  control.id = "wgs_settings";
  control.settings.push({ id: "reference_library", kind: "path", moveContents: true });
  const { baseURL, tempRoot } = await withTestServer(t, {
    manifest,
    async runProcess(_script, args) {
      return { exitCode: 0, stdout: args.at(-1) === folder ? '[null,"cloud"]' : '["network"]', stderr: "" };
    },
  });
  const folder = path.join(tempRoot, "Dropbox");
  await mkdir(folder);
  await writeFile(path.join(folder, "synthetic-data"), "6bytes");
  await writeFile(path.join(tempRoot, "config.toml"), `reference_library = ${JSON.stringify(folder)}\n`);
  const read = (body) => apiFetch(baseURL, "/api/next/settings/storage", { body });
  assert.deepEqual(await (await read({ path: "/other-folder" })).json(), { placement: { workspace: null, reference_library: "cloud" } });
  assert.deepEqual(await (await read({ candidate: path.join(tempRoot, "network") })).json(), { placement: { candidate: "network" } });
  assert.equal((await read({ candidate: "not-an-absolute-folder" })).status, 400);
  const usage = await (await read({ usage: true })).json();
  assert.equal(usage.bytes.reference_library, 6);
  assert.doesNotMatch(JSON.stringify(usage), /synthetic-data|Dropbox/);
});

test("#2009: the report bridge only opens the redacted draft after consent and never while offline", async (t) => {
  const opened = [];
  const draftURL = new URL("https://github.com/WGSExtract/wgsextract-cli/issues/new");
  draftURL.search = new URLSearchParams({
    template: "bug_report.yml", title: "Synthetic failure", "what-happened": "[redacted]", diagnostics: "Offline diagnostics",
  });
  const { baseURL } = await withTestServer(t, {
    manifest: { ...testManifest(), id: "wgs-extract" },
    async runProcess() {
      return { exitCode: 0, stdout: JSON.stringify({ details: {
        url: draftURL.href, diagnostics: "Offline diagnostics", title: "Synthetic failure", description: "[redacted]",
        file: "/private/local/report.md",
      } }), stderr: "" };
    },
    async openBrowser(url) { opened.push(url.href); },
  });
  const send = (action, body) => apiFetch(baseURL, `/api/next/problem-report/${action}`, { body });
  const setNetwork = (mode) => apiFetch(baseURL, "/api/network-settings", { body: { mode } });
  await setNetwork("off");
  const preview = await (await send("preview", { lastFailed: true, "log-lines": 5 })).json();
  assert.equal(preview.diagnostics, "Offline diagnostics");
  assert.equal(preview.description, "[redacted]");
  assert.equal("file" in preview || "url" in preview, false);
  assert.equal((await send("open", { id: preview.id, confirmed: true })).status, 403);
  await setNetwork("full");
  assert.equal((await send("open", { id: preview.id })).status, 400);
  assert.equal((await send("open", { id: "not-a-preview", confirmed: true })).status, 409);
  assert.deepEqual(opened, []);
  assert.equal((await send("open", { id: preview.id, confirmed: true, url: "https://example.org" })).status, 200);
  assert.equal((await send("open", { id: preview.id, confirmed: true })).status, 409);
  assert.deepEqual(opened, [draftURL.href]);
});

test("#1992: Next folder edits preserve other settings and need no restart when the CLI is idle", async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  let stops = 0;
  const jobServer = { activeAddress: () => undefined, stop: () => { stops += 1; } };
  const { baseURL, tempRoot } = await withTestServer(t, { manifest, jobServer });
  const read = async () => (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  const folder = path.join(tempRoot, "lab");
  const config = path.join(tempRoot, "config.toml");
  await mkdir(folder);
  await writeFile(config, "threads = 8\n");
  const initial = await read();
  const change = async (action, selected, expected) => apiFetch(baseURL, "/api/next/settings/allowed-roots", {
    body: { action, folder: selected, ...(action === "add" ? { confirmedCanonicalPath: await realpath(selected) } : {}),
      expected, path: initial.path, target: initial.target },
  });
  assert.equal((await change("add", config, initial.allowedRoots)).status, 400);
  assert.equal((await change("add", folder, initial.allowedRoots)).status, 200);
  const added = await read();
  assert.deepEqual(added.allowedRoots, [await realpath(folder)]);
  assert.equal(added.rootsRestartRequired, false);
  assert.equal(stops, 1);
  assert.equal((await change("remove", folder, initial.allowedRoots)).status, 409);

  const concurrency = (maximum) => apiFetch(baseURL, "/api/next/settings/save", {
    body: { path: initial.path, target: initial.target, values: { server_max_jobs: maximum } },
  });
  assert.equal((await concurrency(1.5)).status, 400);
  assert.equal((await concurrency(2)).status, 200);
  assert.equal((await change("remove", added.allowedRoots[0], added.allowedRoots)).status, 200);
  assert.deepEqual((await read()).allowedRoots, []);
  assert.equal((await read()).rootsRestartRequired, false);
  assert.equal((await read()).values.server_max_jobs, 2);
  assert.match(await readFile(config, "utf8"), /threads = 8/);
});

test("#2197: allowed-roots restarts an idle job server immediately and defers while a job is active", async (t) => {
  const cliToken = "live-roots-cli-token";
  let listedJobs = [{ id: "done-1", status: "succeeded" }];
  let failJobs = false;
  const upstream = await listenTestServer(t, (request, response) => {
    if (request.headers.authorization !== `Bearer ${cliToken}`) return response.writeHead(401).end();
    response.setHeader("content-type", "application/json");
    if (request.method === "GET" && request.url === "/v1/jobs") {
      if (failJobs) return response.writeHead(500).end(JSON.stringify({ error: { message: "boom" } }));
      return response.end(JSON.stringify({ jobs: listedJobs }));
    }
    return response.writeHead(404).end("{}");
  });
  const baseAddress = () => ({ url: `http://127.0.0.1:${upstream.address().port}/v1`, token: cliToken });
  let current = baseAddress();
  const stopped = [];
  let starts = 0;
  const jobServer = {
    activeAddress: () => current,
    stop: (onlyAddress) => {
      if (onlyAddress && current !== onlyAddress) return;
      stopped.push(onlyAddress);
      current = undefined;
    },
    address: async () => {
      starts += 1;
      current = baseAddress();
      return current;
    },
  };
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const { baseURL, tempRoot } = await withTestServer(t, { manifest, jobServer });
  const folder = path.join(tempRoot, "genomes");
  await mkdir(folder);
  const read = async () => (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  const initial = await read();
  const send = (payload) => apiFetch(baseURL, "/api/next/settings/allowed-roots", {
    body: { path: initial.path, target: initial.target, ...payload },
  });

  // Idle server (only terminal jobs): adding restarts immediately.
  const firstAddress = current;
  const addedResponse = await send({ action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: initial.allowedRoots });
  assert.equal(addedResponse.status, 200);
  const added = await addedResponse.json();
  assert.deepEqual(added.allowedRoots, [await realpath(folder)]);
  assert.equal(added.rootsRestartRequired, false);
  assert.equal(stopped.length, 1);
  assert.equal(stopped[0], firstAddress);
  assert.equal(starts, 1);
  assert.ok(current && current !== firstAddress);

  // Idle server: removing also restarts immediately.
  const secondAddress = current;
  const removedResponse = await send({ action: "remove", folder: added.allowedRoots[0], expected: added.allowedRoots });
  assert.equal(removedResponse.status, 200);
  assert.equal((await removedResponse.json()).rootsRestartRequired, false);
  assert.equal(stopped.length, 2);
  assert.equal(stopped[1], secondAddress);
  assert.equal(starts, 2);

  // Active running job: change is saved, but restart is deferred without interrupting the job.
  listedJobs = [{ id: "run-1", status: "running" }];
  const deferredResponse = await send({ action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: [] });
  assert.equal(deferredResponse.status, 200);
  const deferred = await deferredResponse.json();
  assert.deepEqual(deferred.allowedRoots, [await realpath(folder)]);
  assert.equal(deferred.rootsRestartRequired, true);
  assert.equal(stopped.length, 2);
  assert.equal((await read()).rootsRestartRequired, true);

  // Explicit apply while running or queued still defers without stopping the server.
  assert.equal((await (await send({ action: "apply" })).json()).rootsRestartRequired, true);
  listedJobs = [{ id: "q-1", status: "queued" }];
  assert.equal((await (await send({ action: "apply" })).json()).rootsRestartRequired, true);
  assert.equal(stopped.length, 2);

  // Once jobs finish, apply restarts the server and clears rootsRestartRequired.
  listedJobs = [{ id: "q-1", status: "succeeded" }];
  const applied = await (await send({ action: "apply" })).json();
  assert.equal(applied.rootsRestartRequired, false);
  assert.equal(stopped.length, 3);
  assert.equal(starts, 3);
  assert.equal((await read()).rootsRestartRequired, false);

  // Fail closed when job status cannot be read: do not kill the running server.
  failJobs = true;
  const unknownResponse = await send({ action: "remove", folder: deferred.allowedRoots[0], expected: deferred.allowedRoots });
  assert.equal(unknownResponse.status, 200);
  assert.equal((await unknownResponse.json()).rootsRestartRequired, true);
  assert.equal(stopped.length, 3);
});

test("#2197: remote/non-loopback requests cannot change allowed roots or invoke the native folder picker", async (t) => {
  let stops = 0;
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const jobServer = { activeAddress: () => undefined, stop: () => { stops += 1; } };
  const { baseURL, tempRoot } = await withTestServer(t, { manifest, hostnames: ["review.test"], jobServer });
  const folder = path.join(tempRoot, "remote-blocked");
  await mkdir(folder);
  const localSettings = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  const remoteHost = `review.test:${new URL(baseURL).port}`;
  const remotePost = (pathname, payload) => new Promise((resolve, reject) => {
    const body = JSON.stringify(payload);
    const req = httpRequest(baseURL, {
      agent: false,
      path: pathname,
      method: "POST",
      headers: {
        host: remoteHost,
        "x-gfc-token": apiToken,
        "content-type": "application/json",
        "content-length": Buffer.byteLength(body),
      },
    }, async (response) => {
      try {
        const chunks = [];
        for await (const chunk of response) chunks.push(chunk);
        resolve({ status: response.statusCode, json: JSON.parse(Buffer.concat(chunks).toString("utf8")) });
      } catch (error) {
        reject(error);
      }
    });
    t.after(() => req.destroy());
    req.on("error", reject);
    req.end(body);
  });

  const remoteSettings = await remotePost("/api/next/settings", {});
  assert.equal(remoteSettings.status, 200);
  assert.equal(remoteSettings.json.remote, true);

  const remoteAdd = await remotePost("/api/next/settings/allowed-roots", {
    action: "add",
    folder,
    expected: localSettings.allowedRoots,
    path: localSettings.path,
    target: localSettings.target,
  });
  assert.equal(remoteAdd.status, 403);
  const remoteApply = await remotePost("/api/next/settings/allowed-roots", {
    action: "apply",
    path: localSettings.path,
    target: localSettings.target,
  });
  assert.equal(remoteApply.status, 403);
  const remotePick = await remotePost("/api/path/pick", { kind: "directory", title: "Add a folder" });
  assert.equal(remotePick.status, 403);

  assert.equal(stops, 0);
  assert.deepEqual((await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json()).allowedRoots, []);
});

test("#2197: job admission gate serializes submissions against allowed-roots restarts", async (t) => {
  const { withJobSubmission } = await import("../dist/web/src/server/job-admission-gate.js");
  let activeGeneration = 1;
  let listedJobs = [];
  const jobsChecks = [];
  const submittedTo = [];
  let submissionInFlight = false;
  let holdSubmission;
  let submissionEntered;
  let holdJobsCheck;
  let jobsCheckEntered;

  t.after(() => {
    holdSubmission?.resolve();
    holdJobsCheck?.resolve();
  });
  const startUpstream = async (generation, token) => {
    const srv = await listenTestServer(t, (request, response) => {
      if (request.headers.authorization !== `Bearer ${token}`) return response.writeHead(401).end();
      response.setHeader("content-type", "application/json");
      if (request.method === "GET" && request.url === "/v1/jobs") {
        jobsChecks.push({ generation, submissionHeld: submissionInFlight });
        jobsCheckEntered?.();
        const respond = () => response.end(JSON.stringify({ jobs: listedJobs }));
        if (holdJobsCheck) void holdJobsCheck.promise.then(respond);
        else respond();
        return;
      }
      if (request.method === "POST" && request.url === "/v1/ops/quick") {
        submittedTo.push(generation);
        submissionEntered?.();
        const respond = () => {
          submissionInFlight = false;
          listedJobs.push({ id: `job-gen-${generation}-${submittedTo.length}`, status: "running" });
          response.writeHead(202).end(JSON.stringify({ id: listedJobs.at(-1).id, status: "running" }));
        };
        if (holdSubmission) {
          submissionInFlight = true;
          void holdSubmission.promise.then(respond);
        } else {
          respond();
        }
        return;
      }
      response.writeHead(404).end("{}");
    });
    return { url: `http://127.0.0.1:${srv.address().port}/v1`, token };
  };

  const gen1 = await startUpstream(1, "tok-gen-1");
  const gen2 = await startUpstream(2, "tok-gen-2");
  let current = gen1;
  let activeAddressReads = 0;
  let addressCalls = 0;
  let stopCount = 0;
  const jobServer = {
    activeAddress: () => {
      activeAddressReads += 1;
      return current;
    },
    stop: async (onlyAddress) => {
      if (onlyAddress && current !== onlyAddress) return;
      stopCount += 1;
      current = undefined;
    },
    address: async () => {
      addressCalls += 1;
      if (!current) {
        activeGeneration = 2;
        current = gen2;
      }
      return current;
    },
  };
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const { baseURL, context, tempRoot } = await withTestServer(t, { manifest, jobServer });
  let onWorkspaceChecked;
  let workspaceMoveRevision = context.workspaceMoveRevision;
  Object.defineProperty(context, "workspaceMoveRevision", {
    configurable: true,
    enumerable: true,
    get() {
      onWorkspaceChecked?.();
      return workspaceMoveRevision;
    },
    set(value) {
      workspaceMoveRevision = value;
    },
  });
  const folder = path.join(tempRoot, "raced-folder");
  await mkdir(folder);
  const initial = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();

  // Race A (submission-first): an allowed-roots restart queues behind an in-flight job submission,
  // then sees the new running job during its idle check and defers without stopping gen 1.
  holdSubmission = Promise.withResolvers();
  const inFlightEntered = Promise.withResolvers();
  submissionEntered = inFlightEntered.resolve;

  const submitA = apiFetch(baseURL, "/v1/ops/quick", { body: { sample: "a" } });
  await inFlightEntered.promise;
  const readsBefore = activeAddressReads;
  const rootsA = apiFetch(baseURL, "/api/next/settings/allowed-roots", {
    body: { action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: initial.allowedRoots, path: initial.path, target: initial.target },
  });
  // A zero-wait probe submission is refused exactly while a restart is queued or running. Wait
  // until the restart is queued or has started its idle check without starving Windows NTFS I/O.
  const restartPending = async () => withJobSubmission(jobServer, async () => false, { waitMs: 0 }).catch(() => true);
  const gateDeadline = Date.now() + 15_000;
  for (let turns = 0; ; turns += 1) {
    if (jobsChecks.length > 0 || activeAddressReads > readsBefore || await restartPending()) break;
    assert.ok(Date.now() < gateDeadline, "the allowed-roots request never reached the admission gate");
    if (turns < 10) await new Promise(setImmediate);
    else await new Promise((resolve) => setTimeout(resolve, 5));
  }
  assert.equal(activeAddressReads, readsBefore, "the restart must not start while a submission is in flight");
  assert.deepEqual(jobsChecks, []);

  const releaseA = holdSubmission;
  holdSubmission = undefined;
  submissionEntered = undefined;
  releaseA.resolve();
  const [submitARes, rootsARes] = await Promise.all([submitA, rootsA]);
  assert.equal(submitARes.status, 202);
  assert.equal(rootsARes.status, 200);
  assert.equal((await rootsARes.json()).rootsRestartRequired, true);
  assert.deepEqual(jobsChecks, [{ generation: 1, submissionHeld: false }]);
  assert.equal(stopCount, 0, "the server must not stop after the in-flight submission created a running job");
  assert.deepEqual(submittedTo, [1]);

  // Race B (restart-first): a restart holds the gate mid idle-check when a submission arrives.
  // The submission must wait for the restart and capture the replacement server (gen 2), not gen 1.
  listedJobs = [];
  holdJobsCheck = Promise.withResolvers();
  const checkEntered = Promise.withResolvers();
  jobsCheckEntered = checkEntered.resolve;

  const applyB = apiFetch(baseURL, "/api/next/settings/allowed-roots", {
    body: { action: "apply", path: initial.path, target: initial.target },
  });
  await checkEntered.promise;
  const addressCallsBefore = addressCalls;
  // assertCurrentWorkspace reads context.workspaceMoveRevision right before serveJobServerBridge
  // enters withJobSubmission; waiting for that read plus two event-loop turns puts submitB at the
  // admission gate (or already past an ungated address capture) without any sleep.
  const submitAtGate = Promise.withResolvers();
  onWorkspaceChecked = submitAtGate.resolve;
  const submitB = apiFetch(baseURL, "/v1/ops/quick", { body: { sample: "b" } });
  await submitAtGate.promise;
  onWorkspaceChecked = undefined;
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  const addressCallsDuringRestart = addressCalls - addressCallsBefore;
  const submittedDuringRestart = [...submittedTo];

  const releaseJobsCheck = holdJobsCheck;
  holdJobsCheck = undefined;
  jobsCheckEntered = undefined;
  releaseJobsCheck.resolve();

  const [applyBRes, submitBRes] = await Promise.all([applyB, submitB]);
  assert.deepEqual(submittedDuringRestart, [1], "submission must wait while restart holds the gate");
  assert.equal(applyBRes.status, 200);
  assert.equal((await applyBRes.json()).rootsRestartRequired, false);
  assert.equal(submitBRes.status, 202);
  assert.equal(stopCount, 1);
  assert.equal(activeGeneration, 2);
  assert.deepEqual(submittedTo, [1, 2], "waiting submission must land on the replacement server (generation 2)");
  assert.equal(addressCallsDuringRestart, 0, "submission must not capture the server address before the restart gate opens");
});

test("#2197: failed replacement start or stop timeout reports restart failure and keeps rootsRestartRequired set", async (t) => {
  const cliToken = "fail-restart-token";
  const upstream = await listenTestServer(t, (request, response) => {
    if (request.headers.authorization !== `Bearer ${cliToken}`) return response.writeHead(401).end();
    response.setHeader("content-type", "application/json");
    if (request.method === "GET" && request.url === "/v1/jobs") return response.end(JSON.stringify({ jobs: [] }));
    return response.writeHead(404).end("{}");
  });
  const freshAddress = () => ({ url: `http://127.0.0.1:${upstream.address().port}/v1`, token: cliToken });
  let current = freshAddress();
  let nextAddressResult = undefined;
  let stopError = undefined;
  let addressCalls = 0;
  const jobServer = {
    activeAddress: () => current,
    stop: async (onlyAddress) => {
      if (onlyAddress && current !== onlyAddress) return;
      if (stopError) throw stopError;
      current = undefined;
    },
    address: async () => {
      addressCalls += 1;
      current = nextAddressResult;
      return current;
    },
  };
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const { baseURL, tempRoot } = await withTestServer(t, { manifest, jobServer });
  const folder = path.join(tempRoot, "fail-restart-folder");
  await mkdir(folder);
  const read = async () => (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  const initial = await read();
  const send = (payload) => apiFetch(baseURL, "/api/next/settings/allowed-roots", {
    body: { path: initial.path, target: initial.target, ...payload },
  });

  // Replacement returns undefined: folder is saved, but failure is reported explicitly and rootsRestartRequired stays set.
  const failedAdd = await (await send({ action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: initial.allowedRoots })).json();
  assert.deepEqual(failedAdd.allowedRoots, [await realpath(folder)]);
  assert.equal(failedAdd.rootsRestartRequired, true);
  assert.equal(failedAdd.rootsRestartFailed, true);
  assert.equal(addressCalls, 1);
  assert.equal((await read()).rootsRestartRequired, true);

  // Retrying apply while replacement still fails does NOT clear rootsRestartRequired just because activeAddress() is undefined.
  const failedApply = await (await send({ action: "apply" })).json();
  assert.equal(failedApply.rootsRestartRequired, true);
  assert.equal(failedApply.rootsRestartFailed, true);
  assert.equal(addressCalls, 2);

  // Once replacement can start, apply recovers and clears rootsRestartRequired.
  nextAddressResult = freshAddress();
  const recovered = await (await send({ action: "apply" })).json();
  assert.equal(recovered.rootsRestartRequired, false);
  assert.equal(recovered.rootsRestartFailed, undefined);
  assert.equal(addressCalls, 3);

  // Stop timeout: reports failure explicitly, keeps rootsRestartRequired set, and never calls address().
  stopError = new Error("Timed out waiting for job server to stop");
  const timedOut = await (await send({ action: "remove", folder: failedAdd.allowedRoots[0], expected: failedAdd.allowedRoots })).json();
  assert.equal(timedOut.rootsRestartRequired, true);
  assert.equal(timedOut.rootsRestartFailed, true);
  assert.equal(addressCalls, 3, "must not start a colliding replacement after stop times out");
  assert.equal((await read()).rootsRestartRequired, true);
});

test("#2101: Next Settings shows German job history labels for German Accept-Language", async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const jobServer = { activeAddress: () => undefined };
  const { baseURL, tempRoot, context } = await withTestServer(t, { manifest, jobServer, defaultLocale: undefined });
  await writeFile(path.join(tempRoot, "manifest.json"), JSON.stringify({
    ...manifest,
    summary: "Tests localized settings.",
    pages: manifest.pages.map((page) => ({ ...page, summary: "Settings." })),
  }));
  context.localizedBundleLoader.load = (locale, preferences) =>
    loadLocalizedBundle(locale, context.repoRoot, tempRoot, tempRoot, preferences);

  const response = await apiFetch(baseURL, "/api/next/settings", {
    body: {},
    headers: { "accept-language": "en;q=0.2,de-DE;q=0.9" },
  });
  const { jobHistoryLabels, error } = await response.json();
  assert.equal(response.status, 200, error);
  assert.equal(jobHistoryLabels.title, "Auftragsverlauf");
  assert.equal(jobHistoryLabels.usageMany, "%{count} Aufträge · %{size} MiB");
});

test("#2101: Next saves job history limits as TOML integers without changing other settings", async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const jobServer = { activeAddress: () => undefined };
  const { baseURL, tempRoot } = await withTestServer(t, { manifest, jobServer });
  const config = path.join(tempRoot, "config.toml");
  await writeFile(config, "threads = 8\n");
  const read = async () => (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  const { path: displayed, target } = await read();
  const save = (values) => apiFetch(baseURL, "/api/next/settings/save", { body: { path: displayed, target, values } });
  assert.equal((await save({ server_job_history_min_jobs: -1 })).status, 400);
  assert.equal((await save({ server_job_history_max_bytes: "10" })).status, 400);
  assert.equal(await readFile(config, "utf8"), "threads = 8\n");
  assert.equal((await save({ server_job_history_min_jobs: 0, server_job_history_max_bytes: 10485760 })).status, 200);
  assert.match(await readFile(config, "utf8"), /^server_job_history_min_jobs = 0$/m);
  assert.match(await readFile(config, "utf8"), /^server_job_history_max_bytes = 10485760$/m);
  assert.match(await readFile(config, "utf8"), /^threads = 8$/m);
  const { values } = await read();
  assert.equal(values.server_job_history_min_jobs, 0);
  assert.equal(values.server_job_history_max_bytes, 10485760);
});

test("#2083: Storage saves only the selected TOML keys and keeps the original cache folder on a bad save", async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const jobServer = { activeAddress: () => undefined };
  const { baseURL, tempRoot } = await withTestServer(t, { manifest, jobServer });
  const config = path.join(tempRoot, "config.toml");
  const original = 'threads = 8\n[storage]\nworking_copies = "never"\npreserved = true\n';
  await writeFile(config, original);
  const read = async () => (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  const { path: displayed, target, values } = await read();
  assert.equal(values.working_copies, "never");
  const save = (values) => apiFetch(baseURL, "/api/next/settings/save", { body: { path: displayed, target, values } });
  assert.equal((await save({ working_copies: "sometimes" })).status, 400);
  assert.equal((await save({ working_copy_idle_hours: -1 })).status, 400);
  assert.equal(await readFile(config, "utf8"), original);
  const folder = path.join(tempRoot, "ssd");
  assert.equal((await save({
    working_copies: "always", working_copy_dir: folder, working_copy_max_size: 12.5, working_copy_idle_hours: 0,
  })).status, 200);
  const saved = parseToml(await readFile(config, "utf8"));
  assert.equal(saved.threads, 8);
  assert.deepEqual({ ...saved.storage }, {
    preserved: true, working_copies: "always", working_copy_dir: folder, working_copy_max_size: 12.5, working_copy_idle_hours: 0,
  });
  assert.equal((await read()).values.working_copy_idle_hours, 0);
});

test("#2083: only the authenticated loopback working-copy routes reach the CLI", async (t) => {
  const copyID = "a".repeat(64);
  const cliToken = "example-cli-cache-token";
  const listRoute = "/v1/working-copies";
  const upstream = await listenTestServer(t, (request, response) => {
    if (request.headers.authorization !== `Bearer ${cliToken}`) return response.writeHead(401).end();
    response.setHeader("content-type", "application/json");
    if (request.method === "GET" && request.url === listRoute) {
      return response.end(JSON.stringify({ idle_hours: 24, copies: [{ id: copyID, in_use: true }] }));
    }
    if (request.method === "DELETE" && request.url === `${listRoute}/${copyID}`) {
      return response.writeHead(409).end(JSON.stringify({ error: {
        code: "working_copy_busy", message: "Working copy is in use.",
      } }));
    }
    return response.writeHead(418).end("{}");
  });
  const address = { url: `http://127.0.0.1:${upstream.address().port}/v1`, token: cliToken };
  const manifest = { ...testManifest(), id: "wgs-extract" };
  const { baseURL } = await withTestServer(t, { manifest, jobServer: { address: async () => address } });
  assert.equal((await fetch(`${baseURL}${listRoute}`)).status, 401);
  assert.equal((await apiFetch(baseURL, `${listRoute}/all`, { method: "DELETE" })).status, 404);
  assert.equal((await apiFetch(baseURL, `${listRoute}?cache=/private`)).status, 400);
  assert.equal((await (await apiFetch(baseURL, listRoute)).json()).copies[0].id, copyID);
  const deletion = await apiFetch(baseURL, `${listRoute}/${copyID}`, { method: "DELETE" });
  assert.equal(deletion.status, 409);
  assert.equal((await deletion.json()).error.code, "working_copy_busy");
});

test("#2203: only authenticated loopback job-history removal routes reach the CLI", async (t) => {
  const cliToken = "example-cli-history-token";
  const upstream = await listenTestServer(t, async (request, response) => {
    if (request.headers.authorization !== `Bearer ${cliToken}`) return response.writeHead(401).end();
    response.setHeader("content-type", "application/json");
    if (request.method === "DELETE" && request.url === "/v1/job-history/done-1") {
      return response.end(JSON.stringify({ removed: ["done-1"] }));
    }
    if (request.method === "DELETE" && request.url === "/v1/job-history/active-1") {
      return response.writeHead(409).end(JSON.stringify({ error: {
        code: "job_active", message: "Active job cannot be removed.",
      } }));
    }
    if (request.method === "POST" && request.url === "/v1/job-history/remove") {
      let raw = "";
      for await (const chunk of request) raw += chunk;
      const body = JSON.parse(raw);
      return response.end(JSON.stringify({ removed: body.ids ?? [] }));
    }
    return response.writeHead(418).end("{}");
  });
  const address = { url: `http://127.0.0.1:${upstream.address().port}/v1`, token: cliToken };
  const manifest = { ...testManifest(), id: "wgs-extract" };
  const { baseURL, port } = await withTestServer(t, { manifest, jobServer: { address: async () => address } });

  assert.equal((await fetch(`${baseURL}/v1/job-history/done-1`, { method: "DELETE" })).status, 401);
  assert.equal((await rawRequest(port, "/v1/job-history/done-1", {
    method: "DELETE", headers: { host: "lan.example", "x-gfc-token": apiToken },
  })).status, 403);
  assert.equal((await apiFetch(baseURL, "/v1/job-history/done-1?force=1", { method: "DELETE" })).status, 400);
  assert.equal((await apiFetch(baseURL, "/v1/job-history/remove?all=1", { body: { ids: ["done-1"] } })).status, 400);
  assert.equal((await apiFetch(baseURL, "/v1/job-history/bad%2Fid", { method: "DELETE" })).status, 404);
  assert.equal((await apiFetch(baseURL, "/v1/job-history/done-1")).status, 404);

  const single = await apiFetch(baseURL, "/v1/job-history/done-1", { method: "DELETE" });
  assert.equal(single.status, 200);
  assert.deepEqual(await single.json(), { removed: ["done-1"] });

  const active = await apiFetch(baseURL, "/v1/job-history/active-1", { method: "DELETE" });
  assert.equal(active.status, 409);
  assert.equal((await active.json()).error.code, "job_active");

  const bulk = await apiFetch(baseURL, "/v1/job-history/remove", { body: { ids: ["done-1", "done-2"] } });
  assert.equal(bulk.status, 200);
  assert.deepEqual(await bulk.json(), { removed: ["done-1", "done-2"] });
});

test("#2052: tool checks keep reports redacted and show friendly paths only in the local inventory", async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const address = await mockJobServer(t, (request, response) => {
    const url = request.url;
    if (url === "/v1/jobs/check/events") return response.end("event: status\ndata: {\"status\":\"succeeded\"}\n\n");
    response.setHeader("content-type", "application/json");
    if (url === "/v1/ops/deps/list") return response.end(JSON.stringify({ id: "check", status: "running" }));
    if (url !== "/v1/jobs/check") { response.writeHead(404).end(); return; }
    response.end(JSON.stringify({
      id: "check", status: "succeeded", result: {
        inputs: ["/private/probe"],
        details: { tools: [
          { name: "WGSExtract-cli", group: "mandatory", version: "wgsextract 0.12.0", path: "/private/wgsextract" },
          { name: "samtools", group: "mandatory", version: "samtools 1.21 /private/probe", path: path.join(homedir(), "bin", "samtools") },
          { name: "java17", group: "optional", version: 'openjdk version "17.0.10"', path: "/private/java" },
          { name: "bcftools", group: "mandatory", version: "Error: secret-probe-token", path: "/private/bcftools" },
          { name: "vep", group: "optional", status: "unavailable", note: "Not built for this architecture", environment: "vep" },
          { name: "dorado", group: "optional", status: "missing", environment: "jartools", can_install: true,
            license_acceptance_required: true,
            license: { name: "Example Public License", terms: "Research use only", url: "https://example.org/license" } },
        ] },
      },
    }));
  });

  await t.test("#2009: Next reuses the fixed Classic licensed action only after consent and a fresh CLI tool check", async (t) => {
    const manifest = { ...testManifest(), id: "wgs-extract" };
    manifest.pages.push({ id: "tools", sections: [{ id: "tool-management", controls: [{
      id: "tools", rowActions: [
        { id: "tool-install-licensed", command: { executable: "fixture-installer", arguments: ["deps", "install", "{{row.tool}}", "--accept-license"] } },
        { id: "tool-uninstall", command: { executable: "fixture-installer", arguments: ["deps", "uninstall", "{{row.tool}}"] } },
      ],
    }] }] });
    const license = { name: "Fixture license", terms: "Research only", url: "https://example.org/terms" };
    let installed = false;
    const address = await mockJobServer(t, (request, response) => {
      if (request.url === "/v1/jobs/probe/events") return response.end('event: status\ndata: {"status":"succeeded"}\n\n');
      response.setHeader("content-type", "application/json");
      if (request.url === "/v1/ops/deps/list") return response.end('{"id":"probe","status":"running"}');
      if (request.url !== "/v1/jobs/probe") return response.writeHead(404).end();
      response.end(JSON.stringify({ id: "probe", status: "succeeded", result: { details: { tools: [{
        name: "dorado", group: "optional", can_install: !installed, can_uninstall: installed,
        environment: "jartools", license_acceptance_required: true, license,
      }] } } }));
    });
    const { baseURL, calls } = await withTestServer(t, {
      manifest, setupRevision: 3, jobServer: { address: async () => address, startupLog: () => ["starting", "ready"] },
    }, { fresh: true });
    const route = "/api/next/setup/tool/stream";
    const body = { setupRevision: 3, tool: "dorado", action: "install", allowDownload: true };
    const run = (patch = {}) => apiFetch(baseURL, route, { body: { ...body, ...patch } });
    assert.equal((await run()).status, 403);
    assert.equal((await run({ tool: "--help" })).status, 400);
    await apiFetch(baseURL, "/api/network-settings", { body: { consent: "accepted", mode: "low" } });
    assert.equal((await run({ setupRevision: 2 })).status, 409);
    assert.equal((await run({ allowDownload: false })).status, 403);
    assert.equal((await run({ acceptLicense: true, licenseURL: "https://example.org/old" })).status, 403);
    assert.equal(calls.runProcess.length, 0);
    const events = await readNDJSON(await run({ acceptLicense: true, licenseURL: license.url, executable: "untrusted" }));
    assert.equal(events.find(({ type }) => type === "output").text, "hello from process\n");
    assert.equal(events.at(-1).result.exitCode, 0);
    assert.equal(calls.runProcess[0].executable, "fixture-installer");
    assert.deepEqual(calls.runProcess[0].args, ["deps", "install", "dorado", "--accept-license"]);
    installed = true;
    assert.equal((await run()).status, 409);
    await apiFetch(baseURL, "/api/network-settings", { body: { mode: "off" } });
    assert.equal((await readNDJSON(await run({ action: "remove" }))).at(-1).result.exitCode, 0);
    assert.deepEqual(calls.runProcess[1].args, ["deps", "uninstall", "dorado"]);
    const logPath = "/api/next/setup/job-server";
    assert.equal((await fetch(`${baseURL}${logPath}`, { method: "POST" })).status, 401);
    assert.deepEqual(await (await apiFetch(baseURL, logPath, { body: {} })).json(), { log: ["starting", "ready"] });
  });
  const { baseURL, context } = await withTestServer(t, { manifest, jobServer: { address: async () => address } });
  const check = () => apiFetch(baseURL, "/api/next/tools", { body: {} });
  const response = await (await check()).text();
  const inventory = JSON.parse(response);
  assert.equal(inventory.cliVersion, "0.12.0");
  assert.equal(inventory.tools.find((item) => item.name === "samtools").version, "1.21");
  assert.equal(inventory.tools.find((item) => item.name === "java17").version, "17.0.10");
  assert.equal(inventory.tools.find((item) => item.name === "bcftools").status, "blocked");
  assert.doesNotMatch(response, /private|secret-probe-token|Example Public License/);
  assert.equal(inventory.tools.find((item) => item.name === "samtools").location, undefined);
  const localResponse = await (await apiFetch(baseURL, "/api/next/tools", { body: { diagnostics: true } })).text();
  const local = JSON.parse(localResponse);
  assert.match(local.tools.find((item) => item.name === "samtools").location, /^(~|%USERPROFILE%)\/bin\/samtools$/);
  assert.equal(local.tools.find((item) => item.name === "vep").note, "Not built for this architecture");
  const dorado = local.tools.find((item) => item.name === "dorado");
  assert.equal(dorado.licenseAcceptanceRequired, true);
  assert.deepEqual(dorado.license, { name: "Example Public License", terms: "Research use only", url: "https://example.org/license" });
  assert.doesNotMatch(localResponse, /secret-probe-token|\/private\/probe/);
  context.jobServer = undefined;
  assert.equal((await (await check()).json()).status, "runtime_unavailable");
});

test("#1992: replacing a config symlink does not send a Next draft to the new target", {
  skip: process.platform === "win32" && "File symlinks need elevated permissions on Windows",
}, async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  const control = manifest.pages[0].sections[0].controls[1];
  control.id = "wgs_settings";
  control.settings.push({ id: "keep_awake", kind: "toggle", value: false });
  const { baseURL, tempRoot } = await withTestServer(t, { manifest });
  const config = path.join(tempRoot, "config.toml");
  const first = path.join(tempRoot, "first.toml");
  const second = path.join(tempRoot, "second.toml");
  for (const profile of [first, second]) await writeFile(profile, "keep_awake = false\n");
  await symlink(first, config);
  const { path: displayed, target } = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  await unlink(config);
  await symlink(second, config);
  const save = await apiFetch(baseURL, "/api/next/settings/save", {
    body: { path: displayed, target, values: { keep_awake: true } },
  });
  assert.equal(save.status, 409);
  for (const profile of [first, second]) assert.equal(await readFile(profile, "utf8"), "keep_awake = false\n");
});

test("#1113: gene.iobio hand-off needs fresh consent and passes only gene and build to the browser", async (t) => {
  const launched = [];
  const { baseURL } = await withTestServer(t, { openBrowser: async (url) => { launched.push(url); } });
  const route = "/api/gene/iobio/open";
  const choice = { gene: "BRCA1", build: "hg38" };
  const consent = { ...choice, consentVersion: 2 };
  assert.equal((await apiFetch(baseURL, route, { body: consent, headers: { "x-gfc-token": "" } })).status, 401);
  assert.equal((await apiFetch(baseURL, route, { body: choice })).status, 403);
  assert.equal((await apiFetch(baseURL, route, { body: { ...choice, consentVersion: 1 } })).status, 403, "The old notice does not authorize a new launch.");
  assert.equal((await apiFetch(baseURL, route, { body: { ...consent, build: "t2t" } })).status, 400);
  assert.equal((await apiFetch(baseURL, route, { body: { ...consent, gene: "BRCA1&sample0=test" } })).status, 400);
  assert.deepEqual(launched, []);

  // Capture the system browser launch, not a live request to the service.
  const result = await apiFetch(baseURL, route, { body: {
    ...consent, vcf: "/private/local.vcf.gz", sample: "private-sample", url: "https://example.org",
  } });
  assert.equal(result.status, 200);
  assert.deepEqual(await result.json(), { ok: true });
  assert.equal(launched.length, 1);
  const [url] = launched;
  assert.equal(`${url.origin}${url.pathname}`, "https://gene.iobio.io/");
  assert.deepEqual(Object.fromEntries(url.searchParams), { gene: "BRCA1", build: "GRCh38" });

  const { geneIobioConsent: receipt } = JSON.parse(await readFile(appSettingsPath(), "utf8"));
  assert.ok(Number.isFinite(Date.parse(receipt.acceptedAt)));
  assert.deepEqual(Object.keys(receipt).sort(), ["acceptedAt", "version"]);
  assert.equal((await apiFetch(baseURL, route, { body: choice })).status, 403, "A stored receipt cannot open another gene.");
  assert.equal(launched.length, 1);
});

test("#1596: desktop evidence opens only a known command on the published certification page", async (t) => {
  const launched = [];
  const { baseURL } = await withTestServer(t, { openBrowser: async (url) => { launched.push(url.href); } });
  const route = "/api/certification/open";
  const body = { command: "qc fastqc" };
  assert.equal((await apiFetch(baseURL, route, { body, headers: { "x-gfc-token": "" } })).status, 401);
  assert.equal((await apiFetch(baseURL, route, { body: { command: "https://example.org/" } })).status, 404);
  assert.deepEqual(launched, []);

  const result = await apiFetch(baseURL, route, { body: { ...body, url: "https://example.org/" } });
  assert.equal(result.status, 200);
  assert.deepEqual(launched, ["https://wgse.bio/wgsextract-cli/certification.html#command-qc-fastqc"]);
});

test("#1726: troubleshooting opens only a public guide in the system browser after network consent", async (t) => {
  const opened = [];
  const { baseURL } = await withTestServer(t, { openBrowser: async (url) => { opened.push(url.href); } }, { fresh: true });
  const route = "/api/docs/open";
  const page = "https://wgse.bio/wgsextract-cli/docs/error-codes.html";
  const url = `${page}#fastq_input_missing`;
  assert.equal((await apiFetch(baseURL, route, { body: { url } })).status, 403);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { consent: "accepted" } })).status, 200);
  assert.equal((await apiFetch(baseURL, route, { body: { url }, headers: { "x-gfc-token": "" } })).status, 401);
  for (const invalid of ["https://example.org/", `${page}?sample=private#usage`, `${page}#usage%20sample`]) {
    assert.equal((await apiFetch(baseURL, route, { body: { url: invalid } })).status, 400);
  }
  assert.deepEqual(opened, []);

  const result = await apiFetch(baseURL, route, { body: { url } });
  assert.equal(result.status, 200);
  assert.deepEqual(opened, [url]);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { mode: "off" } })).status, 200);
  assert.equal((await apiFetch(baseURL, route, { body: { url } })).status, 403);
  assert.deepEqual(opened, [url]);
});

test("Next Learn opens only exact public links after consent", async (t) => {
  const opened = [];
  const { baseURL } = await withTestServer(t, { openBrowser: async (url) => { opened.push(url.href); } }, { fresh: true });
  const route = "/api/docs/open";
  const url = "https://h600.org/wiki/HomePage";
  assert.equal((await apiFetch(baseURL, route, { body: { url } })).status, 403);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { consent: "accepted" } })).status, 200);
  for (const invalid of [`${url}?sample=private`, `${url}#unexpected`, "https://h600.org/wiki/NotInLearn"]) {
    assert.equal((await apiFetch(baseURL, route, { body: { url: invalid } })).status, 400);
  }
  assert.equal((await apiFetch(baseURL, route, { body: { url }, headers: { "x-gfc-token": "" } })).status, 401);
  assert.deepEqual(opened, []);
  assert.equal((await apiFetch(baseURL, route, { body: { url } })).status, 200);
  assert.deepEqual(opened, [url]);
});

test("Next checks current Network mode before opening installation help and rejects stale github.io host", async (t) => {
  const opened = [];
  const { baseURL } = await withTestServer(t, { openBrowser: async (url) => { opened.push(url.href); } });
  const staleUrl = "https://wgsextract.github.io/wgsextract-cli/installation.html";
  assert.equal((await apiFetch(baseURL, "/api/docs/open", { body: { url: staleUrl } })).status, 400);
  assert.equal((await apiFetch(baseURL, "/api/next/docs/link", { body: { url: staleUrl } })).status, 400);
  const url = "https://wgse.bio/wgsextract-cli/installation.html";
  const open = () => apiFetch(baseURL, "/api/docs/open", { body: { url } });
  assert.equal((await open()).status, 200);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { mode: "off" } })).status, 200);
  assert.equal((await open()).status, 403);
  assert.deepEqual(opened, [url]);
});

test("#2679: /api/setup/report-problem enforces external network consent before opening GitHub issues", async (t) => {
  const opened = [];
  const { baseURL } = await withTestServer(t, { openBrowser: async (url) => { opened.push(url.href); } }, { fresh: true });
  const body = { title: "Setup failed", details: "Details" };
  assert.equal((await apiFetch(baseURL, "/api/setup/report-problem", { body })).status, 403);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { consent: "accepted" } })).status, 200);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { mode: "off" } })).status, 200);
  assert.equal((await apiFetch(baseURL, "/api/setup/report-problem", { body })).status, 403);
  assert.deepEqual(opened, []);
});

test("#2204: About project repository link opens only after network consent and rejects altered URLs", async (t) => {
  const opened = [];
  const { baseURL } = await withTestServer(t, { openBrowser: async (url) => { opened.push(url.href); } }, { fresh: true });
  const route = "/api/docs/open";
  const url = "https://github.com/WGSExtract/wgsextract-cli";
  assert.equal((await apiFetch(baseURL, route, { body: { url } })).status, 403);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { consent: "accepted" } })).status, 200);
  for (const invalid of [`${url}?sample=private`, `${url}#frag`, `${url}/issues`]) {
    assert.equal((await apiFetch(baseURL, route, { body: { url: invalid } })).status, 400);
  }
  assert.equal((await apiFetch(baseURL, route, { body: { url }, headers: { "x-gfc-token": "" } })).status, 401);
  assert.deepEqual(opened, []);
  assert.equal((await apiFetch(baseURL, route, { body: { url } })).status, 200);
  assert.deepEqual(opened, [url]);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { mode: "off" } })).status, 200);
  assert.equal((await apiFetch(baseURL, route, { body: { url } })).status, 403);
  assert.deepEqual(opened, [url]);
});

test("#2169: only the exact calculator URL can open in the system browser after consent", async (t) => {
  const opened = [];
  const { baseURL } = await withTestServer(t, { openBrowser: async (url) => { opened.push(url.href); } }, { fresh: true });
  const url = "https://hirisplex.erasmusmc.nl/";
  const open = (target) => apiFetch(baseURL, "/api/docs/open", { body: { url: target } });
  assert.equal((await open(url)).status, 403);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { consent: "accepted" } })).status, 200);
  for (const invalid of [`${url}?sample=private`, `${url}#private`, `${url}upload`]) {
    assert.equal((await open(invalid)).status, 400);
  }
  assert.deepEqual(opened, []);
  assert.equal((await open(url)).status, 200);
  assert.deepEqual(opened, [url]);
});

test("#2171: lineage YFull and HRAS links open only after consent and reject tampered URLs", async (t) => {
  const opened = [];
  const { baseURL } = await withTestServer(t, { openBrowser: async (url) => { opened.push(url.href); } }, { fresh: true });
  const validUrls = [
    "https://www.yfull.com/tree/J-ZS241/",
    "https://hras.yseq.net/?dna_type=y&hg=J-ZS241",
    "https://www.yfull.com/mtree/H1a%2B152/",
    "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152",
  ];
  assert.equal((await apiFetch(baseURL, "/api/docs/open", { body: { url: validUrls[0] } })).status, 403);
  assert.equal((await apiFetch(baseURL, "/api/next/docs/link", { body: { url: validUrls[1] } })).status, 403);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { consent: "accepted" } })).status, 200);
  for (const invalid of [
    "https://www.yfull.com/tree/J-ZS241/?sample=private",
    "https://hras.yseq.net/?dna_type=y&hg=J-ZS241&sample=private",
    "https://hras.yseq.net/?dna_type=y&hg=NA",
    "https://hras.yseq.net/?dna_type=other&hg=J-ZS241",
  ]) {
    assert.equal((await apiFetch(baseURL, "/api/docs/open", { body: { url: invalid } })).status, 400);
    assert.equal((await apiFetch(baseURL, "/api/next/docs/link", { body: { url: invalid } })).status, 400);
  }
  assert.deepEqual(opened, []);
  for (const url of validUrls) {
    assert.equal((await apiFetch(baseURL, "/api/docs/open", { body: { url } })).status, 200);
    const linkResp = await apiFetch(baseURL, "/api/next/docs/link", { body: { url } });
    assert.equal(linkResp.status, 200);
    assert.deepEqual(await linkResp.json(), { href: url });
  }
  assert.deepEqual(opened, validUrls);
  assert.equal((await apiFetch(baseURL, "/api/network-settings", { body: { mode: "off" } })).status, 200);
  assert.equal((await apiFetch(baseURL, "/api/docs/open", { body: { url: validUrls[0] } })).status, 403);
  assert.equal((await apiFetch(baseURL, "/api/next/docs/link", { body: { url: validUrls[1] } })).status, 403);
  assert.deepEqual(opened, validUrls);
});

test("#2204: /api/next/settings returns local app, bundle and installed CLI versions without starting the CLI", async (t) => {
  const manifest = testManifest();
  manifest.id = "wgs-extract";
  manifest.version = "0.14.0";
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  manifest.setup = {
    steps: [
      {
        id: "install-cli",
        kind: "setupScript",
        label: "Install CLI",
        value: "scripts/install.sh",
        toolVersion: "v0.14.0",
        installedVersionFile: "{{bundleWorkspace}}/runtime/.wgsextract-release-tag",
        legacyPixiVersionFile: "{{bundleWorkspace}}/runtime/pixi.toml",
      },
    ],
  };

  let addressCalls = 0;
  let active = undefined;
  const { baseURL, tempRoot, calls } = await withTestServer(t, {
    manifest,
    appVersion: "0.14.0",
    appVersionDev: true,
    jobServer: {
      address: async () => {
        addressCalls += 1;
        return active;
      },
      activeAddress: () => active,
      stop: () => {},
    },
  }, { fresh: true });

  const read = async () => (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();

  // Before CLI is installed and with no active server, cliVersion is omitted (never falls back to expected toolVersion).
  const initial = await read();
  assert.equal(initial.appVersion, "0.14.0");
  assert.equal(initial.appVersionDev, true);
  assert.equal(initial.bundleVersion, "0.14.0");
  assert.equal(Object.hasOwn(initial, "cliVersion"), false);
  assert.equal(addressCalls, 0);
  assert.equal(calls.runProcess.length, 0);

  // Legacy pixi.toml fallback works locally when no marker file exists.
  const runtimeDir = path.join(tempRoot, "runtime");
  await mkdir(runtimeDir, { recursive: true });
  await writeFile(path.join(runtimeDir, "pixi.toml"), '[workspace]\nversion = "0.8.10"\n');
  assert.equal((await read()).cliVersion, "0.8.10");

  // Installed release tag marker takes precedence over pixi.toml and strips leading v before digits.
  await writeFile(path.join(runtimeDir, ".wgsextract-release-tag"), "v0.14.0\n");
  assert.equal((await read()).cliVersion, "0.14.0");

  // Active running local job server's loopback /v1/health overrides marker file without spawning anything.
  const healthServer = await listenTestServer(t, (request, response) => {
    if (request.url === "/v1/health" && request.headers.authorization === "Bearer cli-token") {
      response.writeHead(200, { "content-type": "application/json" });
      response.end(JSON.stringify({ ok: true, version: "0.14.2" }));
      return;
    }
    response.writeHead(404);
    response.end();
  });
  const { port } = healthServer.address();
  active = { url: `http://127.0.0.1:${port}/v1`, token: "cli-token" };
  assert.equal((await read()).cliVersion, "0.14.2");
  assert.equal(addressCalls, 0);
  assert.equal(calls.runProcess.length, 0);
});

test("#1090: opening viewer files uses API authentication and rejects traversal or non-local paths", async (t) => {
  const manifest = testManifest();
  manifest.id = "wgs-extract";
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const { baseURL, tempRoot } = await withTestServer(t, { manifest });
  const outside = path.join(tempRoot, "outside.bam");
  await writeFile(outside, "not indexed yet");
  for (const route of ["/api/viewer/open", "/api/viewer/close"]) {
    const response = await apiFetch(baseURL, route, { body: { path: outside, id: "unknown" }, headers: { "x-gfc-token": "" } });
    assert.equal(response.status, 401);
  }
  const response = await apiFetch(baseURL, "/api/viewer/open", { body: { path: outside } });
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { problem: "indexMissing", fileName: "outside.bam" });
  for (const badPath of [`${tempRoot}/sub/../outside.bam`, "relative.bam", "https://example.com/outside.bam"]) {
    assert.equal((await apiFetch(baseURL, "/api/viewer/open", { body: { path: badPath } })).status, 403);
  }
});

/** fetch() cannot spoof Host, so attacks that rely on it go through http.request. */
function rawRequest(port, route, { method = "POST", headers = {}, body = "" } = {}) {
  return new Promise((resolve, reject) => {
    const request = httpRequest({ agent: false, host: "127.0.0.1", port, path: route, method, headers }, (response) => {
      let text = "";
      response.setEncoding("utf8");
      response.on("data", (chunk) => {
        text += chunk;
      });
      response.on("end", () => resolve({ status: response.statusCode, headers: response.headers, text }));
    });
    request.on("error", reject);
    request.end(body);
  });
}

function within(promise, ms, what) {
  let timer;
  const timeout = new Promise((_resolve, reject) => {
    timer = setTimeout(() => reject(new Error(`${what} did not settle within ${ms} ms`)), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

async function readNDJSON(response) {
  const text = await response.text();
  return text.trim().split("\n").filter(Boolean).map((line) => JSON.parse(line));
}

const runContext = { fieldValues: { sample: "HG001" }, checkedOptions: {}, configValues: {}, rowValues: {} };

test("#1090: viewer permits the bundled CRAM WASM but not outside connections or inline scripts", async (t) => {
  const { baseURL, tempRoot } = await withTestServer(t);
  await mkdir(path.join(tempRoot, "web"), { recursive: true });
  await writeFile(path.join(tempRoot, "web", "viewer.html"), '<meta name="gfc-api-token" content="">');
  const response = await fetch(`${baseURL}/viewer`);
  assert.equal(response.status, 200);
  assert.match(await response.text(), new RegExp(apiToken));
  const policy = response.headers.get("content-security-policy");
  assert.match(policy, /script-src 'self' 'wasm-unsafe-eval'/);
  assert.match(policy, /connect-src 'self';/);
  assert.doesNotMatch(policy, /'unsafe-eval'|'unsafe-inline'.*script-src|https:|localhost:\*/);
  const main = await fetch(baseURL);
  assert.doesNotMatch(main.headers.get("content-security-policy"), /wasm-unsafe-eval/);
});

test("#1090: vendored viewer assets are served locally without exposing neighbouring files", async (t) => {
  const { baseURL, tempRoot } = await withTestServer(t);
  await mkdir(path.join(tempRoot, "vendor", "igv"), { recursive: true });
  await writeFile(path.join(tempRoot, "vendor", "igv", "igv.min.js"), "/* bundled igv */");
  await writeFile(path.join(tempRoot, "private.txt"), "not public");
  const response = await fetch(`${baseURL}/vendor/igv/igv.min.js`);
  assert.equal(response.status, 200);
  assert.equal(await response.text(), "/* bundled igv */");
  const escape = await fetch(`${baseURL}/vendor/igv/%2e%2e/%2e%2e/private.txt`);
  assert.equal(escape.status, 404);
});

test("#1090: viewer documents and library ship in the existing desktop resource mappings", async (t) => {
  const { baseURL, tempRoot, context } = await withTestServer(t);
  const shell = path.resolve("web/packagers/tauri");
  const config = JSON.parse(await readFile(path.join(shell, "tauri.conf.json"), "utf8"));
  for (const [source, target] of Object.entries(config.bundle.resources)) {
    if (target.startsWith("app/")) {
      await cp(path.resolve(shell, source), path.join(tempRoot, target), { recursive: true });
    }
  }
  context.distRoot = path.join(tempRoot, "app/dist");
  context.webRoot = path.join(tempRoot, "app/web");
  for (const route of ["/viewer", "/viewer.css", "/client/genome-viewer.js", "/vendor/igv/igv.min.js", "/vendor/igv/LICENSE"]) {
    const response = await fetch(`${baseURL}${route}`);
    assert.equal(response.status, 200, route);
    assert.ok((await response.text()).length > 0, route);
  }
});

test("audit regression: cross-origin simple requests and DNS rebinding cannot run commands", async (t) => {
  const { port, calls } = await withTestServer(t);
  const attack = JSON.stringify({
    action: { title: "pwn", command: { executable: "/bin/sh", arguments: ["-c", "touch /tmp/pwned"] } },
    context: runContext,
  });
  const attempts = [
    // A text/plain "simple" CORS request from an evil page: no preflight, no token.
    { "content-type": "text/plain", host: `127.0.0.1:${port}`, origin: "http://evil.example" },
    // DNS rebinding: same-origin from the browser's view, but the Host names the attacker's domain.
    { "content-type": "application/json", host: `evil.example:${port}`, origin: `http://evil.example:${port}` },
    // Spoofed Origin/Host that look local, still without the per-launch token.
    { "content-type": "application/json", host: `127.0.0.1:${port}`, origin: `http://127.0.0.1:${port}` },
  ];
  for (const headers of attempts) {
    for (const route of ["/api/run", "/api/run/stream", "/api/run/stop", "/api/config/save", "/api/bundle/load", "/api/setup/stream"]) {
      const response = await rawRequest(port, route, { headers, body: attack });
      assert.ok([401, 403].includes(response.status), `${route} with ${JSON.stringify(headers)} returned ${response.status}`);
    }
  }
  assert.deepEqual(calls.runProcess, []);
});

test("API requests need the token, a local Host, a matching Origin, and JSON bodies", async (t) => {
  const { port, calls } = await withTestServer(t);
  const host = `127.0.0.1:${port}`;
  const body = JSON.stringify({ action: { pageID: "main", sectionID: "run", actionID: "run" }, context: runContext });
  const json = "application/json";

  const statuses = {
    missingToken: (await rawRequest(port, "/api/manifest", { method: "GET", headers: { host } })).status,
    wrongToken: (await rawRequest(port, "/api/manifest", { method: "GET", headers: { host, "x-gfc-token": `${apiToken.slice(0, -1)}X` } })).status,
    foreignHost: (await rawRequest(port, "/api/manifest", { method: "GET", headers: { host: `attacker.test:${port}`, "x-gfc-token": apiToken } })).status,
    wrongPortHost: (await rawRequest(port, "/api/manifest", { method: "GET", headers: { host: "127.0.0.1:1", "x-gfc-token": apiToken } })).status,
    foreignOrigin: (await rawRequest(port, "/api/run/stream", { headers: { host, origin: "http://evil.example", "x-gfc-token": apiToken, "content-type": json }, body })).status,
    textPlain: (await rawRequest(port, "/api/run/stream", { headers: { host, "x-gfc-token": apiToken, "content-type": "text/plain" }, body })).status,
    foreignHostIndex: (await rawRequest(port, "/", { method: "GET", headers: { host: `attacker.test:${port}` } })).status,
    localhostAlias: (await rawRequest(port, "/api/manifest", { method: "GET", headers: { host: `localhost:${port}`, "x-gfc-token": apiToken } })).status,
    sameOrigin: (await rawRequest(port, "/api/run/stream", { headers: { host, origin: `http://${host}`, "x-gfc-token": apiToken, "content-type": "application/json; charset=utf-8" }, body })).status,
  };

  assert.deepEqual(statuses, {
    missingToken: 401,
    wrongToken: 401,
    foreignHost: 403,
    wrongPortHost: 403,
    foreignOrigin: 403,
    textPlain: 415,
    foreignHostIndex: 403,
    localhostAlias: 200,
    sameOrigin: 200,
  });
  assert.equal(calls.runProcess.length, 1);
});

test("index.html bootstraps the token for the page and every response carries a strict CSP", async (t) => {
  const { baseURL } = await withTestServer(t);

  const response = await fetch(`${baseURL}/`);
  const html = await response.text();

  assert.equal(response.status, 200);
  assert.match(html, new RegExp(`<meta name="gfc-api-token" content="${apiToken}">`));
  assert.equal(response.headers.get("cache-control"), "no-store");
  const csp = response.headers.get("content-security-policy");
  assert.match(csp, /default-src 'none'/);
  assert.match(csp, /script-src 'self'(;|$)/);
  assert.match(csp, /frame-ancestors 'none'/);
  assert.equal(response.headers.get("x-content-type-options"), "nosniff");
  assert.equal(response.headers.get("cross-origin-resource-policy"), "same-origin");
});

test("index.html leaves the token out when the launcher injects it", async (t) => {
  const { baseURL } = await withTestServer(t, { apiTokenInjectedByLauncher: true });

  const html = await (await fetch(`${baseURL}/`)).text();

  assert.match(html, /<meta name="gfc-api-token" content="">/);
  assert.doesNotMatch(html, new RegExp(apiToken));
  assert.doesNotMatch(html, /gfc-dev-reload/);
});

test("index.html embeds the dev-reload instance id only when dev reload is enabled", async (t) => {
  const { baseURL } = await withTestServer(t, { enableDevReload: true, devReloadId: "dev-instance-123" });

  const html = await (await fetch(`${baseURL}/`)).text();

  assert.match(html, /<meta name="gfc-dev-reload" content="dev-instance-123">/);
});

test("launcher tokens are taken out of the environment and validated", () => {
  const environment = { GFC_API_TOKEN: apiToken, PATH: "/bin" };
  assert.equal(takeApiToken(environment), apiToken);
  assert.deepEqual(environment, { PATH: "/bin" });
  assert.match(takeApiToken({}), /^[A-Za-z0-9_-]{43}$/);
  assert.throws(() => takeApiToken({ GFC_API_TOKEN: "short" }), /at least 32/);
});

test("GET /api/manifest localizes with app version and preferred locales", async (t) => {
  const { baseURL, calls } = await withTestServer(t);

  const response = await apiFetch(baseURL, "/api/manifest?locale=fr", { headers: { "accept-language": "es;q=0.5,de;q=0.9,*;q=1" } });
  const body = await response.json();

  assert.equal(response.status, 200);
  assert.equal(body.manifest.id, "test-bundle");
  assert.equal(body.appVersion, "1.2.3");
  assert.deepEqual(calls.localizedLoads, [{ locale: "fr", preferredLocales: ["de", "es"] }]);
});

test("GET /api/manifest omits a blank app version", async (t) => {
  const { baseURL } = await withTestServer(t, { appVersion: " " });

  const body = await (await apiFetch(baseURL, "/api/manifest")).json();

  assert.equal(Object.hasOwn(body, "appVersion"), false);
});

test("POST /api/run/stream renders the referenced manifest action server-side", async (t) => {
  const { baseURL, calls } = await withTestServer(t);

  const response = await apiFetch(baseURL, "/api/run/stream", {
    body: {
      action: { pageID: "main", sectionID: "run", actionID: "run", command: { executable: "/bin/sh", arguments: ["-c", "evil"] } },
      context: { ...runContext, bundleRootPath: "/elsewhere", fileStateValues: { "sample.exists": "true" } },
    },
  });
  const events = await readNDJSON(response);

  assert.equal(response.status, 200);
  assert.deepEqual(events.map((event) => event.type), ["start", "output", "complete"]);
  assert.equal(events[1].stream, "stdout");
  assert.equal(events[2].result.exitCode, 0);
  assert.match(events[2].result.command, /tool HG001$/);
  assert.deepEqual(calls.runProcess.map((call) => [call.executable, call.args]), [["tool", ["HG001"]]]);
});

test("#1970: an authenticated Stop reports cancellation in the open stream and saved Jobs history", async (t) => {
  const started = Promise.withResolvers();
  const { baseURL, tempRoot } = await withTestServer(t, {
    runProcess(_executable, _args, { signal }) {
      return new Promise((_resolve, reject) => {
        signal.addEventListener("abort", () => reject(new Error("Process cancelled.")), { once: true });
        started.resolve();
      });
    },
  });
  const runID = "synthetic-run";
  const response = await apiFetch(baseURL, "/api/run/stream", {
    body: { runID, action: { pageID: "main", sectionID: "run", actionID: "run" }, context: runContext },
  });
  await started.promise;
  const stop = await apiFetch(baseURL, "/api/run/stop", { body: { runID } });
  assert.equal(stop.status, 200);
  const events = await readNDJSON(response);
  assert.equal(events.at(-1)?.type, "cancelled");
  const { loadBundleState } = await import("../dist/web/src/server/bundle-state.js");
  const { jobHistory } = await loadBundleState(tempRoot);
  assert.deepEqual(jobHistory.map(({ title, kind }) => ({ title, kind })), [{ title: "Run", kind: "cancelled" }]);
});

test("#2009: only actions detached for the interface switch finish after the log closes", { timeout: 5_000 }, async (t) => {
  const interrupted = Promise.withResolvers();
  const detachedLogClosed = Promise.withResolvers();
  const finish = Promise.withResolvers();
  t.after(finish.resolve);
  const ordinarySettled = Promise.withResolvers();
  const saved = Promise.withResolvers();
  const { baseURL, tempRoot } = await withTestServer(t, {
    async runProcess(_executable, [name], { signal }) {
      const stop = new Promise((_, reject) => signal.addEventListener("abort", () => {
        if (name === "ordinary") interrupted.resolve();
        reject(new Error("Process cancelled."));
      }, { once: true }));
      await Promise.race([stop, finish.promise]);
      return { exitCode: 0, stdout: "", stderr: "" };
    },
  }, {
    onRequestClosed(url) {
      if (url === "/api/run/stream?run=switching") detachedLogClosed.resolve();
    },
    onRequestSettled(url) {
      if (url === "/api/run/stream?run=ordinary") ordinarySettled.resolve();
      if (url === "/api/run/stream?run=switching") saved.resolve();
    },
  });
  const start = (runID) => apiFetch(baseURL, `/api/run/stream?run=${runID}`, {
    body: { runID, action: { pageID: "main", sectionID: "run", actionID: "run" }, context: {
      ...runContext, fieldValues: { sample: runID },
    } },
  });
  const [ordinary, switching] = await Promise.all([start("ordinary"), start("switching")]);
  const body = { runIDs: ["switching"] };
  assert.equal((await apiFetch(baseURL, "/api/run/detach", { body, headers: { "x-gfc-token": "" } })).status, 401);
  const detach = await apiFetch(baseURL, "/api/run/detach", { body });
  assert.equal(detach.status, 200);
  await ordinary.body.cancel();
  await switching.body.cancel();
  await Promise.all([interrupted.promise, detachedLogClosed.promise]);
  finish.resolve();
  const { loadBundleState } = await import("../dist/web/src/server/bundle-state.js");
  await Promise.all([ordinarySettled.promise, saved.promise]);
  const { jobHistory } = await loadBundleState(tempRoot);
  assert.equal(jobHistory.filter((job) => job.kind === "success").length, 1);
});

test("a quiet action runs without a Run history entry", async (t) => {
  const { baseURL, context, tempRoot } = await withTestServer(t);
  const action = context.manifest.pages[0].sections[0].actions.find((item) => item.id === "run");
  action.quiet = true;

  const events = await readNDJSON(await apiFetch(baseURL, "/api/run/stream", {
    body: { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: runContext },
  }));

  const start = events.find((event) => event.type === "start");
  const complete = events.find((event) => event.type === "complete");
  assert.ok(start && complete);
  assert.equal(start.historyJobID, undefined);
  assert.equal(complete.result.exitCode, 0);
  assert.equal(complete.result.historyCardID, undefined);
  const { loadBundleState } = await import("../dist/web/src/server/bundle-state.js");
  assert.deepEqual((await loadBundleState(tempRoot)).jobHistory, []);
});

test("a declared result document is read from stdout, and only its files can be opened", async (t) => {
  const { baseURL, calls, context, tempRoot } = await withTestServer(t);
  context.manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"], arguments: ["--json"] };
  const output = path.join(tempRoot, "sample.cram");
  await writeFile(output, "cram");
  const document = { schema: "wgsextract.result/1", status: "ok", outputs: [{ path: output, role: "alignment", size_bytes: 4 }] };
  context.runProcess = async (executable, args, options = {}) => {
    calls.runProcess.push({ executable, args });
    if (executable !== "tool") {
      return { exitCode: 0, stdout: "", stderr: "" };
    }
    await options.onStderr?.("log line\n");
    return { exitCode: 0, stdout: JSON.stringify(document), stderr: "log line\n" };
  };

  const events = await readNDJSON(await apiFetch(baseURL, "/api/run/stream", {
    body: { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: runContext },
  }));
  const unlisted = await apiFetch(baseURL, "/api/result/open", { body: { path: path.join(tempRoot, "index.html"), reveal: false } });
  const listed = await apiFetch(baseURL, "/api/result/open", { body: { path: output, reveal: false } });

  assert.deepEqual(events.map((event) => [event.type, event.stream]), [["start", undefined], ["output", "stderr"], ["complete", undefined]]);
  assert.match(events[0].command, /tool HG001 --json$/);
  assert.equal(events[2].result.resultDocument.outputs[0].role, "alignment");
  assert.equal(unlisted.status, 403);
  assert.equal(listed.status, 200);
  assert.equal(calls.runProcess.length, 1);
  assert.deepEqual(calls.launchExternalProcess.map((call) => call.args), [[output]]);
});

test("only result cards listed in a result document can be shown, as text for a sandboxed frame", async (t) => {
  const { baseURL, context, tempRoot } = await withTestServer(t);
  context.manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"], arguments: ["--json"], cardArguments: ["--card"] };
  context.manifest.pages[0].sections[0].actions[0].resultCard = true;
  const card = path.join(tempRoot, "sample_info.card.html");
  const table = path.join(tempRoot, "sample.tsv");
  const stray = path.join(tempRoot, "other.card.html");
  await writeFile(card, "<!doctype html><title>info</title><pre>Avg Read Length</pre>");
  await writeFile(table, "a\tb");
  await writeFile(stray, "<p>not from a run</p>");
  const document = {
    schema: "wgsextract.result/1",
    status: "ok",
    outputs: [{ path: table, role: "table" }, { path: card, role: "result_card", kind: "html" }],
  };
  context.runProcess = async (executable) => ({ exitCode: 0, stdout: executable === "tool" ? JSON.stringify(document) : "", stderr: "" });

  const events = await readNDJSON(await apiFetch(baseURL, "/api/run/stream", {
    body: { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: runContext },
  }));
  const shown = await apiFetch(baseURL, "/api/result/card", { body: { path: card } });
  const notCard = await apiFetch(baseURL, "/api/result/card", { body: { path: table } });
  const unlisted = await apiFetch(baseURL, "/api/result/card", { body: { path: stray } });

  assert.match(events[0].command, /tool HG001 --json --card$/);
  assert.equal(shown.status, 200);
  assert.deepEqual(await shown.json(), { path: card, name: "sample_info.card.html", html: "<!doctype html><title>info</title><pre>Avg Read Length</pre>" });
  assert.equal(notCard.status, 403);
  assert.equal(unlisted.status, 403);
});

function cardPublicationFingerprint(html) {
  return `wgse-fp1:${createHash("sha256").update(`wgse-fp1\0${Buffer.byteLength(html)}\0${html}`).digest("hex")}`;
}

test("#1971: a fresh manifest load restores the run summary and card, not the terminal transcript", async (t) => {
  const { baseURL, context, tempRoot } = await withTestServer(t);
  const card = path.join(tempRoot, "sample.card.html");
  const manifestPath = path.join(tempRoot, "sample.run.json");
  const originalCard = "<p>Original card</p>";
  await writeFile(card, originalCard);
  const fingerprint = cardPublicationFingerprint(originalCard);
  context.manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"] };
  const [page] = context.manifest.pages;
  const [section] = page.sections;
  section.actions[0].primaryInput = "sample";
  await writeFile(path.join(tempRoot, "manifest.json"), JSON.stringify({
    ...context.manifest, summary: "Tests the action run history.",
    pages: [{ ...page, summary: "Main.", sections: [{ id: section.id, actions: section.actions }] }],
  }));
  context.localizedBundleLoader.load = (locale) => loadLocalizedBundle(locale, context.repoRoot, tempRoot, tempRoot);
  context.runProcess = async () => ({
    exitCode: 0,
    stdout: JSON.stringify({
      schema: "wgsextract.result/1", status: "ok", manifest: manifestPath,
      outputs: [{ path: card, role: "result_card", fingerprint }],
      warnings: [{ code: "reads_unavailable" }, { code: "coverage_unavailable" }],
    }),
    stderr: "private terminal transcript",
  });
  const action = { pageID: "main", sectionID: "run", actionID: "run" };
  const events = await readNDJSON(await apiFetch(baseURL, "/api/run/stream", { body: { action, context: runContext } }));
  assert.equal(events.at(-1).type, "complete");
  const response = await apiFetch(baseURL, "/api/manifest");
  const body = await response.json();
  assert.equal(response.status, 200, body.error);
  const { bundleState: { jobHistory } } = body;
  assert.equal(jobHistory.length, 1);
  const [job] = jobHistory;
  assert.equal(events.at(-1).result.historyCardID, job.id);
  assert.equal(job.resultCard.path, card);
  assert.deepEqual([job.title, job.primaryFile, job.kind, job.warningCount, job.resultDocumentPath], ["Run", "HG001", "warning", 2, manifestPath]);
  assert.ok(job.startedAt > 0 && job.finishedAt >= job.startedAt);
  assert.doesNotMatch(await readFile(path.join(tempRoot, "state.json"), "utf8"), /private terminal transcript/);

  // An unchanged card copied or restored onto a new inode is still the same result.
  await rename(card, `${card}.backup`);
  await cp(`${card}.backup`, card);
  const persistedCard = await apiFetch(baseURL, "/api/jobs/result-card", { body: { id: job.id } });
  assert.equal((await persistedCard.json()).html, originalCard);
  await writeFile(card, "<p>Replaced by a different run</p>");
  assert.equal((await apiFetch(baseURL, "/api/jobs/result-card", { body: { id: job.id } })).status, 404);
  const raced = await readNDJSON(await apiFetch(baseURL, "/api/run/stream", { body: { action, context: runContext } }));
  assert.equal(raced.at(-1).type, "complete");
  assert.equal(raced.at(-1).result.historyCardID, undefined);
});

test("#1971: disk history is bounded and a late completion cannot evict a visible live card", async (t) => {
  const { baseURL, context, tempRoot } = await withTestServer(t);
  context.manifest.pages[0].sections[0].actions[0].primaryInput = "sample";
  context.manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"] };
  const card = path.join(tempRoot, "first.card.html");
  const html = "<p>A warning from the first run</p>";
  await writeFile(card, html);
  const output = { path: card, role: "result_card", fingerprint: cardPublicationFingerprint(html) };
  const slowStarted = Promise.withResolvers();
  const finishSlow = Promise.withResolvers();
  t.after(finishSlow.resolve);
  context.runProcess = async (_command, [input]) => {
    if (input === "slow.bam") {
      slowStarted.resolve();
      await finishSlow.promise;
    }
    return {
      exitCode: 0,
      stdout: JSON.stringify({
        schema: "wgsextract.result/1", status: "ok", outputs: [output], warnings: [{ code: "reads_unavailable" }],
      }),
      stderr: "",
    };
  };
  const action = { pageID: "main", sectionID: "run", actionID: "run" };
  const run = (sample) => apiFetch(baseURL, "/api/run/stream", {
    body: { action, context: { ...runContext, fieldValues: { sample } } },
  }).then(readNDJSON);
  const delayed = run("slow.bam");
  await slowStarted.promise;
  let firstCardID;
  for (let index = 0; index < 200; index += 1) {
    const events = await run(`sample-${index}.bam`);
    if (index === 0) firstCardID = events.at(-1).result.historyCardID;
  }
  finishSlow.resolve();
  await delayed;
  const saved = await apiFetch(baseURL, "/api/state/save", { body: { bundleGeneration: 0, state: { uiMode: "advanced" } } });
  assert.equal(saved.status, 200);
  const { jobHistory } = JSON.parse(await readFile(path.join(tempRoot, "state.json"), "utf8"));
  assert.deepEqual(jobHistory.map(({ primaryFile }) => primaryFile), [
    ...Array.from({ length: 49 }, (_, index) => `sample-${index + 151}.bam`), "slow.bam",
  ]);
  assert.ok(firstCardID);
  assert.ok(jobHistory.every((job) => job.id !== firstCardID));
  const firstCard = await apiFetch(baseURL, "/api/jobs/result-card", { body: { id: firstCardID } });
  assert.equal(firstCard.status, 200);
  assert.equal((await firstCard.json()).html, html);
});

test("PR #530 review: a bug report reads the last action run in the app, not the CLI's last run", async (t) => {
  const { baseURL, context } = await withTestServer(t);
  context.manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"], arguments: ["--json"] };
  context.manifest.pages[0].sections[0].actions.push({
    id: "report",
    title: "Report",
    command: { executable: "tool", arguments: ["report-issue"], optionalArguments: [["--run", "{{lastResultDocumentPath}}"]] },
  });
  const commands = [];
  context.runProcess = async (executable, args) => {
    commands.push(args.join(" "));
    const failed = args[0] === "FAIL";
    const document = { schema: "wgsextract.result/1", command: args[0], status: failed ? "failed" : "ok", exit_code: failed ? 1 : 0 };
    return { exitCode: failed ? 1 : 0, stdout: JSON.stringify(document), stderr: "" };
  };
  const run = async (actionID, sample, extraContext = {}) => {
    const events = await readNDJSON(await apiFetch(baseURL, "/api/run/stream", {
      body: { action: { pageID: "main", sectionID: "run", actionID }, context: { ...runContext, fieldValues: { sample }, ...extraContext } },
    }));
    return events.at(-1).result.lastResultDocumentPaths;
  };
  const savedCommand = async (filePath) => JSON.parse(await readFile(filePath, "utf8")).command;

  // A page cannot point the report at a file of its choosing.
  await run("report", "", { lastResultDocumentPaths: { last: "/etc/passwd" } });
  assert.equal(commands.at(-1), "report-issue --json");

  const afterFailure = await run("run", "FAIL");
  const afterSuccess = await run("run", "HG001");
  const afterReport = await run("report", "");

  assert.equal(await savedCommand(afterFailure.lastFailed), "FAIL");
  assert.equal(await savedCommand(afterSuccess.last), "HG001");
  assert.equal(await savedCommand(afterSuccess.lastFailed), "FAIL");
  assert.equal(commands.at(-1), `report-issue --run ${afterSuccess.last} --json`);
  // The report itself does not become the last run.
  assert.deepEqual(afterReport, afterSuccess);
  assert.equal(await savedCommand(afterReport.last), "HG001");
});

test("review regression: a listed relative output stays tied to its run's workspace, and a failed opener is reported", async (t) => {
  const { baseURL, context, tempRoot } = await withTestServer(t);
  context.manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"], arguments: ["--json"] };
  const document = { schema: "wgsextract.result/1", status: "ok", outputs: [{ path: "report.html", role: "report" }] };
  const otherRoot = path.join(tempRoot, "other-bundle");
  await mkdir(otherRoot);
  await writeFile(path.join(tempRoot, "report.html"), "first");
  await writeFile(path.join(otherRoot, "report.html"), "second");
  context.runProcess = async () => ({ exitCode: 0, stdout: JSON.stringify(document), stderr: "" });
  context.launchExternalProcess = async () => {
    throw new Error("no application can open report.html");
  };

  await readNDJSON(await apiFetch(baseURL, "/api/run/stream", {
    body: { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: runContext },
  }));
  const failedOpen = await apiFetch(baseURL, "/api/result/open", { body: { path: "report.html", reveal: false } });
  context.bundleRoot = otherRoot;
  const otherBundle = await apiFetch(baseURL, "/api/result/open", { body: { path: "report.html", reveal: false } });

  assert.equal(failedOpen.status, 500);
  assert.match((await failedOpen.json()).error, /no application can open/);
  assert.equal(otherBundle.status, 403);
});

test("Open App Data Folder opens the bundle workspace in a window the user can see", async (t) => {
  const { baseURL, calls, context } = await withTestServer(t);

  const response = await apiFetch(baseURL, "/api/open-bundle-workspace", { body: {} });

  assert.equal(response.status, 200);
  assert.equal(calls.runProcess.length, 0);
  assert.equal(calls.launchExternalProcess.length, 1);
  assert.deepEqual(calls.launchExternalProcess[0].args, [context.bundleRoot]);
  assert.equal(calls.launchExternalProcess[0].options.showWindow, true);
});

test("POST /api/run/stream rejects command bodies and unknown actions without running anything", async (t) => {
  const { baseURL, calls } = await withTestServer(t);

  const legacy = await apiFetch(baseURL, "/api/run/stream", {
    body: { action: { title: "Run", command: { executable: "tool", arguments: [] } }, context: runContext },
  });
  const unknown = await apiFetch(baseURL, "/api/run/stream", {
    body: { action: { pageID: "main", sectionID: "run", actionID: "nope" }, context: runContext },
  });
  const badContext = await apiFetch(baseURL, "/api/run/stream", {
    body: { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: { fieldValues: { sample: { nested: true } } } },
  });
  const removedEndpoint = await apiFetch(baseURL, "/api/run", {
    body: { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: runContext },
  });

  assert.equal(legacy.status, 400);
  assert.match((await legacy.json()).error, /Missing required field: pageID/);
  assert.equal(unknown.status, 404);
  assert.equal(badContext.status, 400);
  assert.equal(removedEndpoint.status, 404);
  assert.deepEqual(calls.runProcess, []);
});

test("#1973: data source failures distinguish the missing runtime from an unrelated exit 127", async (t) => {
  const diagnostics = [
    [127, { code: "setup-required", details: "Error: WGS Extract bundle runtime is not installed at /app/runtime.\nRun setup.\n" }],
    [1, { code: "setup-required", details: "Cannot activate WGS Extract's runtime: invalid activation variable. Run Setup again.\n" }],
    [1, { code: "setup-required", details: "run-wgsextract-env.ps1 : Pixi was not found. Run the WGS Extract setup action again.\r\n" }],
    [127, { code: "command-unavailable", details: "scripts/list.sh: a-different-command: command not found\n" }],
    [2, { code: "load-failed", details: "Invalid index: /data/WGS Extract runtime is not installed.bai\n" }],
  ];
  const { baseURL } = await withTestServer(t, {
    async runProcess(_script, [sample]) {
      const [exitCode, diagnostic] = diagnostics[Number(sample)];
      return { exitCode, stdout: "", stderr: diagnostic.details };
    },
  });
  const source = { pageID: "main", sectionID: "run", controlID: "library" };
  for (const [index, [, diagnostic]] of diagnostics.entries()) {
    const response = await apiFetch(baseURL, "/api/datasource", {
      body: { source, context: { ...runContext, fieldValues: { sample: String(index) } } },
    });
    assert.equal(response.status, 500);
    assert.deepEqual((await response.json()).dataSourceError, diagnostic);
  }
});

test("data source row actions replace the declared ones for that control", async (t) => {
  const processCalls = [];
  const { baseURL } = await withTestServer(t, {
    async runProcess(executable, args) {
      processCalls.push({ executable, args });
      if (executable.endsWith("list.sh")) {
        return {
          exitCode: 0,
          stderr: "",
          stdout: JSON.stringify({ rows: [{ id: "hg38" }], rowActions: [{ id: "delete", title: "Delete", command: { executable: "dynamic-delete", arguments: ["{{row.id}}"] } }] }),
        };
      }
      return { exitCode: 0, stdout: "", stderr: "" };
    },
  });
  const reference = { pageID: "main", sectionID: "run", controlID: "library", actionID: "delete" };
  const rowContext = { ...runContext, rowValues: { id: "hg38" } };

  await readNDJSON(await apiFetch(baseURL, "/api/run/stream", { body: { action: reference, context: rowContext } }));
  const payload = await (await apiFetch(baseURL, "/api/datasource", { body: { source: { pageID: "main", sectionID: "run", controlID: "library" }, context: runContext } })).json();
  await readNDJSON(await apiFetch(baseURL, "/api/run/stream", { body: { action: reference, context: rowContext } }));
  const missingSource = await apiFetch(baseURL, "/api/datasource", { body: { source: { pageID: "main", sectionID: "run" }, context: runContext } });

  assert.deepEqual(payload.rows, [{ id: "hg38" }]);
  assert.deepEqual(processCalls.map((call) => [path.basename(call.executable), call.args]), [
    ["static-delete", ["hg38"]],
    ["list.sh", ["HG001"]],
    ["dynamic-delete", ["hg38"]],
  ]);
  assert.equal(missingSource.status, 404);
});

test("POST /api/precheck resolves the precheck from the manifest", async (t) => {
  const { baseURL } = await withTestServer(t);

  const setup = await apiFetch(baseURL, "/api/precheck", { body: { target: { kind: "setup" }, labels: {} } });
  const action = await apiFetch(baseURL, "/api/precheck", { body: { target: { kind: "action", pageID: "main", sectionID: "run", actionID: "run" }, context: runContext, labels: {} } });
  const raw = await apiFetch(baseURL, "/api/precheck", { body: { precheck: { diskSpaceGB: "1" }, labels: {} } });

  assert.equal(setup.status, 200);
  assert.equal(await setup.json(), null);
  assert.equal(action.status, 200);
  assert.equal(raw.status, 400);
});

test("POST /api/setup/stream emits setup completion", async (t) => {
  const { baseURL, calls } = await withTestServer(t);

  const response = await apiFetch(baseURL, "/api/setup/stream", { body: { locale: "en" } });
  const events = await readNDJSON(response);

  assert.equal(response.status, 200);
  assert.equal(events.at(-1).type, "complete");
  assert.equal(events.at(-1).result.status, "ok");
  assert.equal(calls.runProcess.length, 1);
});

for (const timing of ["during", "after"]) {
  test(`#1715 submitted Setup consent cannot run ${timing} bundle replacement`, async (t) => {
    const { baseURL, calls, context } = await withTestServer(t);
    const { setupRevision } = await (await apiFetch(baseURL, "/api/manifest")).json();
    const checking = Promise.withResolvers();
    const changed = Promise.withResolvers();
    t.after(changed.resolve);
    t.mock.method(systemNetworkCost, "detect", async () => {
      checking.resolve();
      await changed.promise;
      return "constrained";
    });
    const pending = apiFetch(baseURL, "/api/setup/stream", { body: { setupRevision, allowLargeDownload: true } });
    await checking.promise;
    if (timing === "during") context.setupContextChanging = true;
    else context.setupRevision = setupRevision + 1;
    changed.resolve();
    const result = await pending;
    assert.equal(result.status, 409);
    assert.equal((await result.json()).error, "setupBundleChanged");
    assert.equal(calls.runProcess.length, 0);
  });
}

test("PR #531 review: nothing starts or writes while the workspace moves, so no change is lost with the old copy", async (t) => {
  let finishMove;
  const moving = new Promise((resolve) => {
    finishMove = resolve;
  });
  t.after(finishMove);
  let started;
  const moveStarted = new Promise((resolve) => {
    started = resolve;
  });
  const { baseURL, calls } = await withTestServer(t, {
    async moveWorkspace() {
      started();
      await moving;
    },
  });

  const move = apiFetch(baseURL, "/api/workspace-location/move", { body: { directory: "/elsewhere" } });
  await moveStarted;
  const blocked = await apiFetch(baseURL, "/api/setup/stream", { body: { locale: "en" } });
  assert.equal(blocked.status, 409);
  assert.equal((await blocked.json()).error, "workspaceMoveInProgress");
  const save = () => apiFetch(baseURL, "/api/config/save", { body: { controlID: "settings", values: { threads: "8" } } });
  assert.equal((await save()).status, 409);
  assert.equal(calls.runProcess.length, 0);

  finishMove();
  assert.equal((await readNDJSON(await move)).at(-1).type, "complete");
  assert.equal((await save()).status, 200);
  const after = await apiFetch(baseURL, "/api/setup/stream", { body: { locale: "en" } });
  assert.equal((await readNDJSON(after)).at(-1).type, "complete");
  assert.equal(calls.runProcess.length, 1);
});

test("#1322: another tab's older settings cannot undo a completed folder move", async (t) => {
  const { baseURL, context, tempRoot } = await withTestServer(t, {
    workspaceMoveRevision: "0",
    async moveWorkspace() {
      await writeFile(path.join(tempRoot, "config.toml"), 'threads = "9"\n');
      await recordWorkspaceMove(context.manifest);
    },
  });
  const manifest = async () => {
    const response = await apiFetch(baseURL, "/api/manifest");
    assert.equal(response.status, 200);
    return response.json();
  };
  const before = (await manifest()).workspaceMoveRevision;
  const move = await readNDJSON(await apiFetch(baseURL, "/api/workspace-location/move", { body: { folder: "/elsewhere" } }));
  assert.equal(move.at(-1).type, "complete");

  const save = (revision) => apiFetch(baseURL, "/api/config/save", {
    headers: { "x-wgse-workspace-revision": revision },
    body: { controlID: "settings", values: { threads: "5" } },
  });
  const blocked = await save(before);
  assert.equal(blocked.status, 409);
  assert.equal((await blocked.json()).error, "workspaceMoveStale");
  assert.match(await readFile(path.join(tempRoot, "config.toml"), "utf8"), /"9"/);
  assert.equal((await save((await manifest()).workspaceMoveRevision)).status, 200);
  assert.match(await readFile(path.join(tempRoot, "config.toml"), "utf8"), /"5"/);
});

test("disconnecting a setup stream cancels the running step and frees the workspace", { timeout: 5_000 }, async (t) => {
  const firstStarted = Promise.withResolvers();
  const firstSettled = Promise.withResolvers();
  const retryStarted = Promise.withResolvers();
  const retrySettled = Promise.withResolvers();
  let runs = 0;
  const { baseURL } = await withTestServer(t, {
    runProcess(_executable, _args, options = {}) {
      return new Promise((_resolve, reject) => {
        options.signal.addEventListener("abort", () => reject(new Error("Process cancelled.")), { once: true });
        if (++runs === 1) firstStarted.resolve();
        else retryStarted.resolve();
      });
    },
  }, {
    onRequestSettled(url) {
      if (url === "/api/setup/stream?attempt=first") firstSettled.resolve();
      if (url === "/api/setup/stream?attempt=retry") retrySettled.resolve();
    },
  });

  const first = await apiFetch(baseURL, "/api/setup/stream?attempt=first", { body: { setupRevision: 0 } });
  await firstStarted.promise;
  const concurrent = await readNDJSON(await apiFetch(baseURL, "/api/setup/stream", { body: {} }));
  await first.body.cancel();
  await firstSettled.promise;
  const retry = await apiFetch(baseURL, "/api/setup/stream?attempt=retry", { body: { setupRevision: 0 } });
  await retryStarted.promise;
  await retry.body.cancel();
  await retrySettled.promise;

  assert.equal(concurrent.at(-1).type, "complete");
  assert.match(concurrent.at(-1).result.error, /already running/);
  assert.equal(runs, 2);
});

test("#1922: a move with leftover files completes and reports the old folder", async (t) => {
  const { baseURL } = await withTestServer(t, {
    async moveWorkspace() {
      return "/old-workspace";
    },
  });
  const response = await apiFetch(baseURL, "/api/workspace-location/move", { body: { folder: "/new-workspace" } });
  assert.deepEqual((await readNDJSON(response)).at(-1), { type: "complete", remainingSource: "/old-workspace" });
});

test("#1234: a client that stops reading and disconnects mid-move releases the workspace lock", async (t) => {
  let blocked;
  const moveBlocked = new Promise((resolve) => {
    blocked = resolve;
  });
  const moveSettled = Promise.withResolvers();
  const progress = { type: "progress", text: "x".repeat(256 * 1024) };
  const { baseURL, port } = await withTestServer(t, {
    async moveWorkspace(_target, emit, signal) {
      while (!signal.aborted) {
        const written = emit(progress);
        const waiting = await Promise.race([written.then(() => false), new Promise((resolve) => setTimeout(resolve, 50, true))]);
        if (waiting) blocked();
        await written;
      }
    },
  }, {
    onRequestSettled(url) {
      // Callback completion alone does not mean the outer route has released the move lease.
      if (url === "/api/workspace-location/move") moveSettled.resolve();
    },
  });

  const body = JSON.stringify({ folder: "/elsewhere" });
  const client = connect(port, "127.0.0.1", () => {
    client.write(`POST /api/workspace-location/move HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\nx-gfc-token: ${apiToken}\r\n`
      + `content-type: application/json\r\ncontent-length: ${Buffer.byteLength(body)}\r\n\r\n${body}`);
    client.pause();
  });
  t.after(() => client.destroy());
  client.on("error", () => {});
  try {
    await within(moveBlocked, 5000, "backpressure");
  }
  finally {
    client.destroy();
  }

  await within(moveSettled.promise, 5000, "the move");
  const after = await apiFetch(baseURL, "/api/setup/stream", { body: { locale: "en" } });
  assert.equal(after.status, 200);
  assert.equal((await readNDJSON(after)).at(-1).type, "complete");
});

test("bundles load only from folders picked in the native dialog", async (t) => {
  const pickerToken = randomUUID();
  const picker = await listenTestServer(t, (request, response) => {
    if (request.headers["x-gfc-token"] !== pickerToken) return response.writeHead(401).end();
    if (request.method !== "GET" || new URL(request.url, "http://localhost").pathname !== "/pick") {
      return response.writeHead(404).end();
    }
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({ path: "/picked/bundle", kind: "directory", cancelled: false }));
  });
  const { baseURL, calls } = await withTestServer(t, { nativePicker: { port: picker.address().port, token: pickerToken } });

  const unpicked = await apiFetch(baseURL, "/api/bundle/load", { body: { path: "/tmp/source-bundle" } });
  const pick = await (await apiFetch(baseURL, "/api/path/pick", { body: { kind: "directory", title: "Bundle" } })).json();
  const picked = await apiFetch(baseURL, "/api/bundle/load", { body: { path: pick.path } });
  const reused = await apiFetch(baseURL, "/api/bundle/load", { body: { path: pick.path } });

  assert.equal(unpicked.status, 403);
  assert.equal(picked.status, 200);
  assert.equal((await picked.json()).sourceRootPath, "/picked/bundle");
  assert.equal(reused.status, 403);
  assert.deepEqual(calls.loadBundle, ["/picked/bundle"]);
});

test("settings are only written to the declared file type of a declared settings editor", async (t) => {
  const { baseURL, tempRoot } = await withTestServer(t);
  const save = (body) => apiFetch(baseURL, "/api/config/save", { body });

  const declared = await save({ controlID: "settings", values: { threads: "8" } });
  const other = await save({ controlID: "settings", path: path.join(tempRoot, "other.toml"), values: { threads: "2", injected: "x" } });
  const shellProfile = await save({ controlID: "settings", path: path.join(tempRoot, ".zshrc"), values: { threads: "1" } });
  const unknownControl = await save({ controlID: "library", values: {} });
  const badState = await apiFetch(baseURL, "/api/state/save", { body: { bundleGeneration: 0, state: { configFilePaths: { settings: path.join(tempRoot, "evil.sh") } } } });

  assert.equal(declared.status, 200);
  assert.equal(await readFile(path.join(tempRoot, "config.toml"), "utf8"), 'threads = "8"\n');
  assert.equal(other.status, 200);
  assert.equal(await readFile(path.join(tempRoot, "other.toml"), "utf8"), 'threads = "2"\n');
  assert.equal(shellProfile.status, 400);
  assert.equal(unknownControl.status, 404);
  assert.equal(badState.status, 400);
});

test("bundle files are served from the workspace only", async (t) => {
  const { baseURL, tempRoot } = await withTestServer(t);
  await writeFile(path.join(tempRoot, "icon.png"), "png");

  const icon = await fetch(`${baseURL}/bundle-file?path=icon.png`);
  const escape = await fetch(`${baseURL}/bundle-file?path=..%2F..%2Fetc%2Fpasswd`);

  assert.equal(icon.status, 200);
  assert.equal(icon.headers.get("content-type"), "image/png");
  assert.equal(escape.status, 404);
});

test("NDJSON streams abort the run and drop the connection when the client goes away", async () => {
  const response = new FailingStreamResponse(2);
  let runSignal;

  await streamNDJSON(response, async (emit, signal) => {
    runSignal = signal;
    await emit({ type: "start" });
    await emit({ type: "output", text: "chunk\n" });
    await new Promise((resolve) => setImmediate(resolve));
    await emit({ type: "output", text: "after failure\n" });
    await emit({ type: "complete" });
  }, (error) => ({ type: "error", error }));

  assert.equal(runSignal.aborted, true);
  assert.equal(response.destroyed, true);
  assert.match(response.destroyError.message, /client disconnected/);
  assert.doesNotMatch(response.body, /after failure/);
});

class FailingStreamResponse extends EventEmitter {
  headersSent = false;
  writableEnded = false;
  destroyed = false;
  destroyError = undefined;
  body = "";
  #writeCount = 0;
  #failOnWrite;

  constructor(failOnWrite) {
    super();
    this.#failOnWrite = failOnWrite;
  }

  writeHead() {
    this.headersSent = true;
  }

  write(chunk) {
    this.#writeCount += 1;
    this.body += String(chunk);
    if (this.#writeCount === this.#failOnWrite) {
      setImmediate(() => this.emit("error", new Error("client disconnected")));
      return false;
    }
    return true;
  }

  end() {
    this.writableEnded = true;
  }

  destroy(error) {
    this.destroyed = true;
    this.destroyError = error;
    this.emit("close");
  }
}

test("the prerequisite routes check the referenced action and install only what the check reports", async (t) => {
  const manifest = testManifest();
  manifest.prerequisites = { command: { executable: "tool", arguments: ["needs"] }, executables: { tool: [] } };
  const hs37d5 = { id: "hs37d5", kind: "genome", name: "hs37d5", installArguments: ["install", "hs37d5"] };
  const { baseURL, calls } = await withTestServer(t, {
    manifest,
    async runProcess(executable, args) {
      calls.runProcess.push({ executable, args });
      return { exitCode: 0, stdout: args[0] === "needs" ? JSON.stringify({ missing: [hs37d5] }) : "", stderr: "" };
    },
  });
  const action = { pageID: "main", sectionID: "run", actionID: "run" };

  const check = await apiFetch(baseURL, "/api/prerequisites", { body: { action, context: runContext } });
  assert.deepEqual(await check.json(), { missing: [hs37d5] });
  const install = await apiFetch(baseURL, "/api/prerequisites/install/stream", { body: { action, context: runContext, id: "hs37d5" } });
  const events = await readNDJSON(install);

  assert.equal(events.at(-1).type, "complete");
  assert.deepEqual(calls.runProcess.map((call) => [call.executable, call.args]), [
    ["tool", ["needs", "HG001"]],
    ["tool", ["needs", "HG001"]],
    ["tool", ["install", "hs37d5"]],
  ]);
});

test("#1591 a fresh desktop blocks downloads until a choice, persists it, and preserves other settings", async (t) => {
  const { baseURL } = await withTestServer(t, {}, { fresh: true });
  const settingsPath = appSettingsPath();
  await mkdir(path.dirname(settingsPath), { recursive: true });
  await writeFile(settingsPath, JSON.stringify({ usersWorkspaces: { "test-bundle": "/kept" } }));

  const settings = "/api/network-settings";
  assert.equal((await apiFetch(baseURL, settings, { body: { mode: "fast" } })).status, 400);
  assert.equal((await apiFetch(baseURL, settings, { body: { allowUpdateChecks: "yes" } })).status, 400);
  assert.equal((await apiFetch(baseURL, settings, { body: { mode: "full" } })).status, 409);
  const setup = "/api/setup/stream";
  assert.equal((await apiFetch(baseURL, setup, { body: {} })).status, 403);
  assert.equal((await apiFetch(baseURL, "/api/gene/iobio/open", { body: {} })).status, 403);

  const declined = await apiFetch(baseURL, settings, { body: { consent: "deferred" } });
  assert.equal((await declined.json()).recordedChoice, true);
  assert.equal((await apiFetch(baseURL, setup, { body: { automatic: true } })).status, 403);
  const stale = await apiFetch(baseURL, settings, { body: { consent: "accepted" } });
  assert.equal((await stale.json()).recordedChoice, false);
  await apiFetch(baseURL, settings, { body: { mode: "off" } });
  const manifest = await (await apiFetch(baseURL, "/api/manifest")).json();
  assert.equal(manifest.networkSettings.consent, "deferred");
  assert.equal(manifest.networkSettings.allowUpdateChecks, false, "Not now turns update checks off");
  assert.equal(manifest.networkSettings.mode, "off");
  assert.equal((await apiFetch(baseURL, setup, { body: {} })).status, 403);
  assert.deepEqual(JSON.parse(await readFile(settingsPath, "utf8")).usersWorkspaces, { "test-bundle": "/kept" });

  // Running setup yourself answers the question Not now put off.
  await apiFetch(baseURL, settings, { body: { mode: "full" } });
  const manual = await apiFetch(baseURL, setup, { body: {} });
  assert.equal(manual.status, 200);
  await readNDJSON(manual);
  const afterSetup = await (await apiFetch(baseURL, settings, { method: "GET" })).json();
  assert.deepEqual([afterSetup.consent, afterSetup.allowUpdateChecks], ["accepted", false]);
});

test("#1591 setup over a metered connection requires confirmation even if the browser sends a request", async (t) => {
  const { baseURL } = await withTestServer(t, {}, { detectedCost: "constrained" });
  const route = "/api/setup/stream";
  assert.equal((await apiFetch(baseURL, route, { body: { automatic: true, allowLargeDownload: true } })).status, 403);
  assert.equal((await apiFetch(baseURL, route, { body: {} })).status, 403);
  const confirmed = await apiFetch(baseURL, route, { body: { allowLargeDownload: true } });
  assert.equal(confirmed.status, 200);
  assert.equal((await readNDJSON(confirmed)).at(-1).type, "complete");
});

async function startPartialStateSave(t, server, payload) {
  const requestID = randomUUID();
  const observed = Promise.withResolvers();
  const observe = (request) => {
    if (request.headers["x-test-request-id"] === requestID) observed.resolve(request);
  };
  server.on("request", observe);
  const body = JSON.stringify(payload);
  const request = httpRequest({
    agent: false,
    hostname: "127.0.0.1",
    port: server.address().port,
    path: "/api/state/save",
    method: "POST",
    headers: {
      "x-gfc-token": apiToken,
      "content-type": "application/json",
      "content-length": Buffer.byteLength(body),
      "x-test-request-id": requestID,
    },
  });
  t.after(() => request.destroy());
  const response = once(request, "response").then(async ([incoming]) => {
    const chunks = [];
    for await (const chunk of incoming) chunks.push(chunk);
    return { status: incoming.statusCode, body: JSON.parse(Buffer.concat(chunks).toString("utf8")) };
  });
  request.write(body.slice(0, 12));
  try {
    const incoming = await Promise.race([
      observed.promise,
      response.then(() => assert.fail("State save answered before its partial request was observed")),
    ]);
    assert.equal(incoming.url, "/api/state/save");
    assert.equal(incoming.complete, false);
  } finally {
    server.off("request", observe);
  }
  return { response, finishBody: () => request.end(body.slice(12)) };
}

test("#2187: /api/state/save binds writes to bundleGeneration and rejects stale delayed requests without patching the new bundle", async (t) => {
  const { baseURL, server, context, tempRoot } = await withTestServer(t, { bundleGeneration: 0 });
  const bundleA = path.join(tempRoot, "bundle-a");
  const bundleB = path.join(tempRoot, "bundle-b");
  await mkdir(bundleA, { recursive: true });
  await mkdir(bundleB, { recursive: true });
  context.bundleRoot = bundleA;

  // Missing or invalid bundleGeneration is rejected with 400.
  for (const body of [
    { state: { fieldValues: { sample: "missing-gen" } } },
    { bundleGeneration: -1, state: { fieldValues: { sample: "neg-gen" } } },
    { bundleGeneration: "0", state: { fieldValues: { sample: "str-gen" } } },
    { bundleGeneration: 1.5, state: { fieldValues: { sample: "float-gen" } } },
  ]) {
    const invalid = await apiFetch(baseURL, "/api/state/save", { body });
    assert.equal(invalid.status, 400);
  }

  const initialManifest = await (await apiFetch(baseURL, "/api/manifest")).json();
  assert.equal(initialManifest.bundleGeneration, 0);

  const saveA = await apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 0, state: { fieldValues: { sample: "from-a" } } },
  });
  assert.equal(saveA.status, 200);
  assert.deepEqual(JSON.parse(await readFile(path.join(bundleA, "state.json"), "utf8")).fieldValues, { sample: "from-a" });

  // Start a save for bundle A whose request body is delayed until after the server switches to bundle B.
  const delayed = await startPartialStateSave(t, server, {
    bundleGeneration: 0,
    state: { fieldValues: { sample: "stale-from-a" }, uiMode: "advanced" },
  });
  try {
    await replaceBundleContext(context, async () => bundleB, (root) => { context.bundleRoot = root; });
    const afterSwitchManifest = await (await apiFetch(baseURL, "/api/manifest")).json();
    assert.equal(afterSwitchManifest.bundleGeneration, 1);
    const saveB = await apiFetch(baseURL, "/api/state/save", {
      body: { bundleGeneration: 1, state: { fieldValues: { sample: "from-b" }, uiMode: "basic" } },
    });
    assert.equal(saveB.status, 200);
  } finally {
    delayed.finishBody();
  }
  const stale = await delayed.response;
  // Bundle B's saved state must be completely untouched by the stale bundle A request.
  const stateB = JSON.parse(await readFile(path.join(bundleB, "state.json"), "utf8"));
  assert.deepEqual(stateB.fieldValues, { sample: "from-b" });
  assert.equal(stateB.uiMode, "basic");
  assert.equal(stale.status, 412);
  assert.equal(stale.body.code, "stale_bundle_generation");

  // Saves arriving while setupContextChanging is true are also rejected as stale.
  context.setupContextChanging = true;
  const duringSwitch = await apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 1, state: { fieldValues: { sample: "during-switch" } } },
  });
  context.setupContextChanging = false;
  assert.equal(duringSwitch.status, 412);
  assert.equal((await duringSwitch.json()).code, "stale_bundle_generation");
  assert.deepEqual(JSON.parse(await readFile(path.join(bundleB, "state.json"), "utf8")).fieldValues, { sample: "from-b" });
});

test("#2187: bundle replacement drains admitted state-file writes without waiting for unfinished HTTP bodies", async (t) => {
  const { baseURL, server, context, tempRoot } = await withTestServer(t, { bundleGeneration: 0 });
  const bundleA = path.join(tempRoot, "bundle-a");
  await mkdir(bundleA, { recursive: true });
  context.bundleRoot = bundleA;

  assert.equal((await apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 0, state: { fieldValues: { sample: "initial" } } },
  })).status, 200);

  const originalWrite = bundleStateIO.writeFileAtomically;
  const writeStarted = Promise.withResolvers();
  const releaseWrite = Promise.withResolvers();
  t.after(releaseWrite.resolve);
  let intercepted = false;
  t.mock.method(bundleStateIO, "writeFileAtomically", async (filePath, contents) => {
    if (!intercepted && contents.includes("admitted-before-switch")) {
      intercepted = true;
      writeStarted.resolve();
      await releaseWrite.promise;
    }
    return originalWrite(filePath, contents);
  });

  // Start a validated save and pause it inside writeFileAtomically() after the final generation check.
  const admittedSave = apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 0, state: { fieldValues: { sample: "admitted-before-switch" } } },
  });
  await writeStarted.promise;

  // Also open a second save whose HTTP body has not finished arriving yet.
  const unfinished = await startPartialStateSave(t, server, {
    bundleGeneration: 0,
    state: { fieldValues: { sample: "unfinished-body" } },
  });

  // Reload the same bundle via replaceBundleContext(): it must wait for the admitted write, not the unfinished HTTP body.
  let switchSettled = false;
  const switching = replaceBundleContext(
    context,
    async () => bundleA,
    (root) => { context.bundleRoot = root; },
  ).then(() => {
    switchSettled = true;
  });

  let staleUnfinished;
  try {
    // Unrelated traffic is unauthorized while the partial save and replacement are still pending.
    assert.equal((await fetch(`${baseURL}/api/state/save`, { method: "POST", signal: t.signal })).status, 401);
    // New writes arriving during setupContextChanging are immediately rejected without blocking replacement.
    const rejectedDuringSwitch = await apiFetch(baseURL, "/api/state/save", {
      body: { bundleGeneration: 0, state: { fieldValues: { sample: "during-switch" } } },
    });
    assert.equal(rejectedDuringSwitch.status, 412);
    assert.equal((await rejectedDuringSwitch.json()).code, "stale_bundle_generation");
    assert.equal(context.setupContextChanging, true);
    assert.equal(switchSettled, false, "bundle replacement waits for an already-admitted writeFileAtomically() to land");

    releaseWrite.resolve();
    assert.equal((await admittedSave).status, 200);
    // The server releases the admitted-write drain before sending the save response.
    assert.equal(switchSettled, true, "bundle replacement must finish while the already-active HTTP body is still open");
    assert.equal(context.setupContextChanging, false);
    assert.equal(context.bundleGeneration, 1);

    // Immediately reloading bundle A sees the committed write rather than pre-write state.
    assert.deepEqual((await loadBundleState(bundleA)).fieldValues, { sample: "admitted-before-switch" });
  } finally {
    releaseWrite.resolve();
    unfinished.finishBody();
    [staleUnfinished] = await Promise.all([unfinished.response, admittedSave, switching]);
  }

  // Finishing the stale unfinished HTTP body afterwards rejects with 412 and leaves state.json untouched.
  assert.equal(staleUnfinished.status, 412);
  assert.equal(staleUnfinished.body.code, "stale_bundle_generation");
  assert.deepEqual((await loadBundleState(bundleA)).fieldValues, { sample: "admitted-before-switch" });
});

test("#2187: bundle replacement drains HTTP saves paused at state-file reads and writes", async (t) => {
  const { baseURL, context, tempRoot } = await withTestServer(t);
  const bundleRoot = path.join(tempRoot, "schedule-state");
  await mkdir(bundleRoot);
  let readState;
  let writeState;
  t.mock.method(bundleStateIO, "readFile", () => readState());
  t.mock.method(bundleStateIO, "writeFileAtomically", (_path, text) => writeState(text));

  for (const pauseAt of ["write", "read"]) {
    await exploreSchedules(async ({ hold }) => {
      context.bundleRoot = bundleRoot;
      context.bundleGeneration = 0;
      context.setupRevision = 0;
      const admitted = Promise.withResolvers();
      let disk = JSON.stringify({ fieldValues: { sample: "before" } });
      let sampleAtCommit;
      const pause = async (stage) => {
        if (stage !== pauseAt) return;
        admitted.resolve();
        await hold(`state-file:${stage}`);
      };
      readState = async () => {
        await pause("read");
        return disk;
      };
      writeState = async (text) => {
        await pause("write");
        disk = text;
      };
      // Enter the in-memory seam before exploring; HTTP and lock I/O are not scheduled steps.
      const saved = apiFetch(baseURL, "/api/state/save", {
        body: { bundleGeneration: 0, state: { fieldValues: { sample: "saved" } } },
      });
      await Promise.race([admitted.promise, saved.then(({ status }) => assert.fail(`Save returned ${status} before state-file ${pauseAt}`))]);
      let replacement;
      return {
        operations: {
          replace() {
            replacement = replaceBundleContext(context, async () => bundleRoot, () => {
              sampleAtCommit = JSON.parse(disk).fieldValues.sample;
            });
          },
        },
        async check() {
          const [response] = await Promise.all([saved, replacement]);
          assert.equal(response.status, 200, `an admitted HTTP save paused at state-file ${pauseAt} must commit`);
          assert.equal(sampleAtCommit, "saved", "bundle replacement must not overtake an admitted write");
          assert.equal(context.bundleGeneration, 1);
        },
      };
    });
  }
});

test("#2187: /api/next/settings and /api/manifest reject with 409 if a bundle switch starts or completes during async reads", async (t) => {
  const manifest = { ...testManifest(), id: "wgs-extract" };
  manifest.pages[0].sections[0].controls[1].id = "wgs_settings";
  const { baseURL, context, tempRoot } = await withTestServer(t, { manifest });
  const bundles = ["dark", "light"].map((theme) => path.join(tempRoot, theme));
  for (const [index, theme] of ["dark", "light"].entries()) {
    await mkdir(bundles[index]);
    await writeFile(path.join(bundles[index], "config.toml"), `threads = ${index + 4}\n`);
    await writeFile(path.join(bundles[index], "state.json"), JSON.stringify({ colorTheme: theme }));
  }

  for (const { route, draining } of [
    { route: "/api/next/settings", draining: false },
    { route: "/api/manifest", draining: false },
    { route: "/api/manifest", draining: true },
  ]) {
    await exploreSchedules(async ({ hold }) => {
      const loadStarted = Promise.withResolvers();
      let replyReleased = false;
      let switchedBeforeReply = false;
      const install = (generation) => {
        context.bundleRoot = bundles[generation];
        context.bundleGeneration = generation;
        context.setupRevision = generation;
      };
      install(0);
      context.localizedBundleLoader = {
        async load() {
          loadStarted.resolve();
          await hold("localized-settings:reply");
          replyReleased = true;
          return { manifest, labels: {} };
        },
      };
      const request = (requestRoute) => apiFetch(baseURL, requestRoute, requestRoute === "/api/manifest" ? {} : { body: {} });
      const response = request(route);
      await Promise.race([loadStarted.promise, response.then(({ status }) => assert.fail(`${route} returned ${status} before the localized read`))]);
      return {
        operations: {
          replace() {
            switchedBeforeReply = !replyReleased;
            if (!switchedBeforeReply) return;
            // While admitted writes drain, the flag is the only change to the captured bundle context.
            if (draining) context.setupContextChanging = true;
            else install(1);
          },
        },
        async check() {
          const result = await response;
          context.setupContextChanging = false;
          if (switchedBeforeReply) {
            assert.equal(result.status, 409, `${route} must refuse while the switch ${draining ? "is draining writes" : "has already committed"}`);
            assert.match((await result.json()).error, /setupBundleChanged/);
          } else {
            assert.equal(result.status, 200);
            assert.equal((await result.json()).bundleGeneration, 0);
          }
          install(1);
          context.localizedBundleLoader = { async load() { return { manifest, labels: {} }; } };
          const fresh = await request("/api/next/settings");
          assert.equal(fresh.status, 200);
          const settings = await fresh.json();
          assert.equal(settings.bundleGeneration, 1);
          assert.equal(settings.bundleWorkspace, bundles[1]);
          assert.equal(settings.colorTheme, "light");
        },
      };
    });
  }
});

test("#2187: server rejects bundle-bound requests carrying a stale x-wgse-bundle-generation header", async (t) => {
  const { baseURL, port, server, calls, context, tempRoot } = await withTestServer(t, {
    bundleGeneration: 1,
    setupRevision: 1,
    nativePicker: {
      url: "http://127.0.0.1:0",
      token: "unused",
    },
  });
  const bundleB = path.join(tempRoot, "bundle-b");
  await mkdir(bundleB, { recursive: true });
  await writeFile(path.join(bundleB, "config.toml"), "threads = 8\n");
  context.bundleRoot = bundleB;

  const staleHeaders = { "x-wgse-bundle-generation": "0" };
  const currentHeaders = { "x-wgse-bundle-generation": "1" };

  // Bundle-bound POST routes carrying old generation 0 must be rejected with 412 before running or writing.
  const staleChecks = [
    ["/api/config/save", { controlID: "settings", values: { threads: "2" } }],
    ["/api/config/load", { controlID: "settings" }],
    ["/api/run/stream", { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: { fieldValues: { sample: "from-a" } } }],
    ["/api/datasource", { source: { pageID: "main", sectionID: "run", controlID: "library" }, context: {} }],
    ["/api/precheck", { target: { kind: "action", pageID: "main", sectionID: "run", actionID: "run" }, context: {}, labels: {} }],
    ["/api/prerequisites", { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: {} }],
    ["/api/existing-output", { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: {} }],
    ["/api/open-bundle-workspace", {}],
    ["/api/storage/summary", {}],
    ["/api/path/pick", { kind: "file", title: "Pick BAM" }],
  ];
  for (const [route, body] of staleChecks) {
    const res = await apiFetch(baseURL, route, { body, headers: staleHeaders });
    assert.equal(res.status, 412, `stale generation must be rejected on ${route}`);
    assert.equal((await res.json()).code, "stale_bundle_generation", `stale code expected on ${route}`);
  }
  assert.equal(calls.runProcess.length, 0, "stale requests must not spawn any process");
  assert.equal(calls.launchExternalProcess.length, 0, "stale requests must not launch external openers");
  assert.equal(await readFile(path.join(bundleB, "config.toml"), "utf8"), "threads = 8\n", "stale config save must not modify bundle B");

  // Even the current generation is rejected with 412 while setupContextChanging is true.
  context.setupContextChanging = true;
  const duringSwitch = await apiFetch(baseURL, "/api/config/save", {
    body: { controlID: "settings", values: { threads: "2" } },
    headers: currentHeaders,
  });
  context.setupContextChanging = false;
  assert.equal(duringSwitch.status, 412);
  assert.equal((await duringSwitch.json()).code, "stale_bundle_generation");

  // Current generation succeeds once the switch is not in progress.
  const validSave = await apiFetch(baseURL, "/api/config/save", {
    body: { controlID: "settings", values: { threads: "12" } },
    headers: currentHeaders,
  });
  assert.equal(validSave.status, 200);
  assert.match(await readFile(path.join(bundleB, "config.toml"), "utf8"), /threads\s*=\s*("12"|12)/);

  // Unfinished HTTP body arriving after bundleGeneration advances is rejected in readBody() before writing.
  const delayedPayload = JSON.stringify({ controlID: "settings", values: { threads: "99" } });
  const delayedRequestID = randomUUID();
  const delayedObserved = Promise.withResolvers();
  const observeDelayed = (request) => {
    if (request.headers["x-test-request-id"] === delayedRequestID) delayedObserved.resolve(request);
  };
  server.on("request", observeDelayed);
  let finishDelayedBody;
  const delayedResponse = new Promise((resolve, reject) => {
    let settled = false;
    const settle = (fn, value) => {
      if (settled) return;
      settled = true;
      fn(value);
    };
    const req = httpRequest({
      agent: false,
      hostname: "127.0.0.1",
      port,
      path: "/api/config/save",
      method: "POST",
      headers: {
        "x-gfc-token": apiToken,
        "x-wgse-bundle-generation": "1",
        "x-test-request-id": delayedRequestID,
        "content-type": "application/json",
        "content-length": Buffer.byteLength(delayedPayload),
      },
    }, (res) => {
      const chunks = [];
      res.on("data", (chunk) => chunks.push(chunk));
      res.on("end", () => {
        try {
          settle(resolve, { status: res.statusCode, body: JSON.parse(Buffer.concat(chunks).toString("utf8")) });
        } catch (error) {
          settle(reject, error);
        }
      });
      res.on("error", (error) => settle(reject, error));
      res.on("close", () => {
        if (!settled) settle(reject, new Error(`Delayed save response closed early (status ${res.statusCode ?? "none"})`));
      });
    });
    req.on("error", (error) => settle(reject, error));
    req.write(delayedPayload.slice(0, 12));
    req.flushHeaders();
    t.after(() => req.destroy());
    finishDelayedBody = () => req.end(delayedPayload.slice(12));
  });
  try {
    await Promise.race([
      delayedObserved.promise,
      delayedResponse.then(() => assert.fail("Delayed config save answered before its partial request was observed")),
    ]);
  } finally {
    server.off("request", observeDelayed);
  }
  context.bundleGeneration = 2;
  finishDelayedBody();
  const delayedResult = await delayedResponse;
  assert.equal(delayedResult.status, 412);
  assert.equal(delayedResult.body.code, "stale_bundle_generation");
  assert.doesNotMatch(await readFile(path.join(bundleB, "config.toml"), "utf8"), /99/);

  // Replacement initialization read (/api/manifest) is not blocked by an old header.
  const manifestRes = await apiFetch(baseURL, "/api/manifest", { headers: staleHeaders });
  assert.equal(manifestRes.status, 200);
  assert.equal((await manifestRes.json()).bundleGeneration, 2);

  // A slow /api/datasource from an old bundle must not populate the replacement bundle's dynamicActions map.
  const dsStarted = Promise.withResolvers();
  const releaseDs = Promise.withResolvers();
  context.runProcess = async () => {
    dsStarted.resolve();
    await releaseDs.promise;
    return {
      exitCode: 0,
      stdout: JSON.stringify({
        rows: [{ id: "old-row" }],
        rowActions: [{ id: "stale-action", title: "Stale", command: { executable: "stale", arguments: [] } }],
      }),
      stderr: "",
    };
  };
  const oldDynamicActions = context.dynamicActions;
  const slowDs = apiFetch(baseURL, "/api/datasource", {
    body: { source: { pageID: "main", sectionID: "run", controlID: "library" }, context: {} },
    headers: { "x-wgse-bundle-generation": "2" },
  });
  await dsStarted.promise;
  const replacementDynamicActions = new Map();
  context.dynamicActions = replacementDynamicActions;
  context.bundleGeneration = 3;
  releaseDs.resolve();
  assert.equal((await slowDs).status, 200);
  assert.equal(oldDynamicActions.size, 0);
  assert.equal(replacementDynamicActions.size, 0, "stale datasource completion must not populate replacement bundle dynamicActions");
});

test("#2253: online-only job report outside the Library refuses view/download/save even if library snapshot fails", async (t) => {
  assert.equal(isCloudOfflineAttributes(WINDOWS_FILE_ATTRIBUTE_OFFLINE), true);
  assert.equal(isCloudOfflineAttributes(WINDOWS_FILE_ATTRIBUTE_RECALL_ON_OPEN), true);
  assert.equal(isCloudOfflineAttributes(WINDOWS_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS), true);
  assert.equal(isCloudOfflineAttributes(WINDOWS_FILE_ATTRIBUTE_DIRECTORY | WINDOWS_FILE_ATTRIBUTE_OFFLINE), false);
  assert.equal(isCloudOfflineAttributes(0x20), false);

  let allowed = [];
  const outputs = [];
  let libraryFails = false;
  const address = await mockJobServer(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    if (url.pathname === "/v1/library") {
      if (libraryFails) {
        return response.writeHead(500, { "content-type": "application/json" }).end(JSON.stringify({ error: "unavailable" }));
      }
      // HTML/PDF reports are absent from the genome Library.
      return response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ people: [], unassigned: [], unlisted: [] }));
    }
    const data = url.pathname === "/v1" ? { allowed_paths: allowed }
      : url.pathname === "/v1/jobs/report-job" ? { id: "report-job", status: "succeeded", result: { outputs } }
      : undefined;
    return response.writeHead(data ? 200 : 404, { "content-type": "application/json" }).end(JSON.stringify(data ?? {}));
  });
  address.concurrentJobEvents = true;
  // Reject a late unauthenticated or foreign request without failing this test.
  assert.equal((await fetch(`${address.url}/library`)).status, 401);
  assert.equal((await fetch(`${address.url}/library`, { headers: { authorization: `Bearer ${apiToken}` } })).status, 401);
  let pickerCalls = 0;
  const pickerToken = randomUUID();
  const picker = await listenTestServer(t, (request, response) => {
    if (request.headers["x-gfc-token"] !== pickerToken) return response.writeHead(401).end();
    if (request.method !== "GET" || new URL(request.url, "http://localhost").pathname !== "/pick") {
      return response.writeHead(404).end();
    }
    pickerCalls++;
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ cancelled: true }));
  });

  const onlineOnlyFiles = new Set();
  const checkedPaths = [];
  const { baseURL, tempRoot } = await withTestServer(t, {
    manifest: { ...testManifest(), id: "wgs-extract" },
    nativePicker: { port: picker.address().port, token: pickerToken },
    jobServer: { activeAddress: () => address, address: async () => address },
    isOnlineOnlyPath: async (filePath) => {
      checkedPaths.push(filePath);
      return onlineOnlyFiles.has(filePath);
    },
  });
  const root = path.join(await realpath(tempRoot), "allowed");
  await mkdir(root);
  const reportHtml = path.join(root, "report.html");
  await writeFile(reportHtml, "<!doctype html><p>Cloud Report</p>");
  allowed = [root];
  outputs.push({ path: reportHtml });
  onlineOnlyFiles.add(reportHtml);

  const receiptRes = await (await apiFetch(baseURL, "/api/next/jobs/report-job/outputs")).json();
  const baseFile = `/api/next/files/jobs/report-job/${receiptRes.files[0].receipt}`;

  // Remove read permission so any attempt to open() the file would fail with EACCES rather than 409 online-only.
  if (process.platform !== "win32") {
    await chmod(reportHtml, 0o000);
    t.after(() => chmod(reportHtml, 0o644).catch(() => {}));
  }

  for (const failSnapshot of [false, true]) {
    libraryFails = failSnapshot;
    for (const [target, options] of [
      [`${baseFile}/view`, {}],
      [`${baseFile}/download`, { method: "POST", headers: { "content-type": "application/json" } }],
      [`${baseFile}/download`, {}],
      [`${baseFile}/save`, { method: "POST", headers: { "content-type": "application/json" } }],
    ]) {
      const blocked = await apiFetch(baseURL, target, options);
      assert.equal(blocked.status, 409);
      assert.match(await blocked.text(), /Make report\.html available on this device first\./);
    }
  }
  assert.equal(pickerCalls, 0);
  assert.ok(checkedPaths.includes(reportHtml));

  // Once local, view succeeds normally.
  onlineOnlyFiles.delete(reportHtml);
  if (process.platform !== "win32") await chmod(reportHtml, 0o644);
  const ok = await apiFetch(baseURL, `${baseFile}/view`);
  assert.equal(ok.status, 200);
  assert.equal(await ok.text(), "<!doctype html><p>Cloud Report</p>");
});

test("#2190: Next UI serves index.html for any /next/* deep path while keeping /next/assets/* strict", async (t) => {
  const { baseURL, port, tempRoot } = await withTestServer(t, {
    manifest: { ...testManifest(), id: "wgs-extract" },
    hostnames: ["phone.local"],
  });
  await mkdir(path.join(tempRoot, "next", "assets"), { recursive: true });
  await writeFile(
    path.join(tempRoot, "next", "index.html"),
    '<!doctype html><head><meta name="gfc-api-token" content=""></head><body>next-app</body>\n',
  );
  await writeFile(path.join(tempRoot, "next", "assets", "app.js"), "console.log('ok');\n");

  for (const deepPath of [
    "/next",
    "/next/",
    "/next/people/minoo-bassari-8dsaf2",
    "/next/task/haplogroups/minoo-bassari-8dsaf2/minoo-cram-4k9p2a",
    "/next/jobs/550e8400",
    "/next/task/dfasta?tool=diploid-consensus&op=consensus%2Fdfasta",
    "/next/references/genomes",
    "/next/settings/network",
  ]) {
    const res = await fetch(`${baseURL}${deepPath}`);
    assert.equal(res.status, 200, `expected 200 for ${deepPath}`);
    const html = await res.text();
    assert.match(html, /next-app/);
    assert.match(html, new RegExp(`content="${apiToken}"`));
  }

  // Phone / remote-host deep link is refused while remote access is off, then serves index.html without desktop token once enabled.
  const fetchRemoteDeepLink = () => new Promise((resolve, reject) => {
    const req = httpRequest(
      { agent: false, host: "127.0.0.1", port, path: "/next/people/minoo-bassari-8dsaf2", headers: { host: `phone.local:${port}` } },
      (res) => {
        const chunks = [];
        res.on("data", (chunk) => chunks.push(chunk));
        res.on("end", () => resolve({ status: res.statusCode, body: Buffer.concat(chunks).toString("utf8") }));
        res.on("error", reject);
      },
    );
    t.after(() => req.destroy());
    req.on("error", reject);
    req.end();
  });
  const remoteDisabledRes = await fetchRemoteDeepLink();
  assert.equal(remoteDisabledRes.status, 403);
  assert.ok(!remoteDisabledRes.body.includes(apiToken));

  const enableRemote = await apiFetch(baseURL, "/api/remote-access/config", {
    body: { action: "enable", password: "remote-deep-link-pass" },
  });
  assert.equal(enableRemote.status, 200);

  const remoteRes = await fetchRemoteDeepLink();
  assert.equal(remoteRes.status, 200);
  assert.match(remoteRes.body, /next-app/);
  assert.match(remoteRes.body, /wgse-remote-access/);
  assert.ok(!remoteRes.body.includes(apiToken));

  const assetRes = await fetch(`${baseURL}/next/assets/app.js`);
  assert.equal(assetRes.status, 200);
  assert.match(await assetRes.text(), /console\.log/);

  const missingAsset = await fetch(`${baseURL}/next/assets/missing.js`);
  assert.equal(missingAsset.status, 404);

  const traversalAsset = await fetch(`${baseURL}/next/assets/../index.html`);
  assert.equal(traversalAsset.status, 200);
  assert.match(await traversalAsset.text(), /next-app/);
});

/** A bundle with one settings page, enough for /api/next/settings to answer. */
function keepAwakeSettingsManifest() {
  return {
    ...testManifest(),
    id: "wgs-extract",
    pages: [
      {
        id: "settings",
        title: "Settings",
        sections: [
          {
            id: "config",
            controls: [
              {
                id: "wgs_settings",
                kind: "configEditor",
                label: "Settings",
                configFile: { path: "{{bundleWorkspace}}/config.toml" },
                settings: [{ id: "keep_awake", key: "keep_awake", label: "Keep awake", value: false }],
              },
            ],
          },
        ],
      },
    ],
  };
}

test("#2190: useNamesInLinks defaults to true, persists via /api/state/save, and appears in /api/next/settings", async (t) => {
  const { baseURL, tempRoot } = await withTestServer(t, { manifest: keepAwakeSettingsManifest() });
  await writeFile(path.join(tempRoot, "config.toml"), "keep_awake = false\n");

  const initial = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  assert.equal(initial.useNamesInLinks, true);

  const badSave = await apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 0, state: { useNamesInLinks: "yes" } },
  });
  assert.equal(badSave.status, 400);

  const saved = await apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 0, state: { useNamesInLinks: false } },
  });
  assert.equal(saved.status, 200);
  assert.equal((await saved.json()).useNamesInLinks, false);

  const after = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  assert.equal(after.useNamesInLinks, false);
});

test("#2301: the health task acknowledgement defaults to false, persists once via /api/state/save, and appears in /api/next/settings", async (t) => {
  const { baseURL, tempRoot } = await withTestServer(t, { manifest: keepAwakeSettingsManifest() });
  await writeFile(path.join(tempRoot, "config.toml"), "keep_awake = false\n");

  const initial = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  assert.equal(initial.healthTasksAcknowledged, false);
  assert.equal(initial.healthTasksConsentVersion, 0);

  const badSave = await apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 0, state: { healthTasksAcknowledged: "yes" } },
  });
  assert.equal(badSave.status, 400);

  const badVersion = await apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 0, state: { healthTasksConsentVersion: -1 } },
  });
  assert.equal(badVersion.status, 400);

  const saved = await apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 0, state: { healthTasksAcknowledged: true, healthTasksConsentVersion: 1 } },
  });
  assert.equal(saved.status, 200);
  const savedJson = await saved.json();
  assert.equal(savedJson.healthTasksAcknowledged, true);
  assert.equal(savedJson.healthTasksConsentVersion, 1);

  // A later save can't withdraw or downgrade the one-time acknowledgement.
  await apiFetch(baseURL, "/api/state/save", {
    body: { bundleGeneration: 0, state: { healthTasksAcknowledged: false, healthTasksConsentVersion: 0 } },
  });
  const after = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  assert.equal(after.healthTasksAcknowledged, true);
  assert.equal(after.healthTasksConsentVersion, 1);
});

test("#2603: manual bundle picking validates raw paths and takes explicit local input", async (t) => {
  const { baseURL, tempRoot } = await withTestServer(t, { macPickerAvailable: false });
  const pick = (body) => apiFetch(baseURL, "/api/path/pick", { body });
  assert.deepEqual(await (await pick({ kind: "file" })).json(), { kind: "file", picker: "manual" });
  const selected = path.join(tempRoot, "manifest.json");
  await writeFile(selected, "{}");
  assert.equal((await pick({ kind: "bundle", selection: ".\\manifest.json" })).status, 400);
  const homeToken = process.platform === "win32" ? "%USERPROFILE%" : "~";
  const traversal = `${homeToken}/../${path.basename(homedir())}`;
  assert.equal((await pick({ kind: "directory", selection: traversal })).status, 400);
  const forwarded = await apiFetch(baseURL, "/api/path/pick", {
    headers: { "x-forwarded-for": "192.0.2.1" },
    body: { kind: "bundle", selection: selected },
  });
  assert.equal(forwarded.status, 401);
  assert.deepEqual(await (await pick({ kind: "bundle", selection: selected })).json(), {
    kind: "bundle", path: selected, cancelled: false,
  });
  assert.equal((await apiFetch(baseURL, "/api/bundle/load", { body: { path: selected } })).status, 200);
});

test("#2603: raw Windows picker paths reject aliases before normalization", () => {
  for (const invalid of ["C:/Lab./Genomes", "C:/Lab /Genomes", "C:/Lab/Genomes ", "C:/Lab/Genomes.",
    "%USERPROFILE%/../Lab", "\\\\server\\share", "\\\\?\\C:\\Lab", "\\\\.\\C:\\Lab", "C:/Lab/Genomes:stream"]) {
    assert.equal(hasUnsafeLocalPathComponents(invalid, "win32"), true, invalid);
  }
  assert.equal(hasUnsafeLocalPathComponents("C:/Lab/Genomes", "win32"), false);
});

test("#2603: scoped bundle picks require the literal manifest.json and a current browse root", async (t) => {
  let roots;
  let root;
  let alternatePath = "Manifest.json";
  const address = await mockJobServer(t, (request, response) => {
    response.setHeader("content-type", "application/json");
    if (request.url === "/v1") return response.end(JSON.stringify({ allowed_paths: roots }));
    const url = new URL(request.url, "http://localhost");
    if (url.pathname !== "/v1/browse") return response.writeHead(404).end();
    if (!roots.length) return response.writeHead(403).end("{}");
    const entries = ["manifest.json", alternatePath]
      .filter((file) => path.posix.dirname(file) === (url.searchParams.get("path") || "."))
      .map((file) => ({ root, path: file, name: path.posix.basename(file), kind: "file" }));
    return response.end(JSON.stringify({ entries, truncated: false }));
  });
  const { baseURL, tempRoot, calls } = await withTestServer(t, {
    macPickerAvailable: false,
    manifest: keepAwakeSettingsManifest(),
    jobServer: { address: async () => address, activeAddress: () => address },
  });
  const folder = await realpath(tempRoot);
  const selected = path.join(folder, "manifest.json");
  await writeFile(selected, "{}");
  await writeFile(path.join(folder, alternatePath), '{"id":"alternate"}', { flag: "wx" }).catch(async (error) => {
    if (error.code !== "EEXIST") throw error;
    // Keep distinct files on filesystems that fold case.
    await mkdir(path.join(folder, "alternate"));
    alternatePath = "alternate/Manifest.json";
    await writeFile(path.join(folder, alternatePath), '{"id":"alternate"}');
  });
  roots = [folder];
  root = createHash("sha256").update(folder).digest("hex");
  const pick = (file) => apiFetch(baseURL, "/api/path/pick", { body: { kind: "bundle", selection: { root, path: file } } });
  const alternate = await pick(alternatePath);
  assert.equal(alternate.status, 400);
  assert.equal((await alternate.json()).error, "Choose a bundle manifest or archive.");
  const picked = await pick("manifest.json");
  assert.equal(picked.status, 200);
  assert.equal((await picked.json()).path, selected);

  roots = [];
  const load = await apiFetch(baseURL, "/api/bundle/load", { body: { path: selected, mode: "manual" } });
  assert.equal(load.status, 403);
  assert.deepEqual(calls.loadBundle, []);
});

test("#2603: Allow Folder returns the canonical target and rejects a retargeted alias", async (t) => {
  const { baseURL, tempRoot } = await withTestServer(t, {
    macPickerAvailable: false,
    manifest: keepAwakeSettingsManifest(), jobServer: { activeAddress: () => undefined, stop: () => {} },
  });
  const config = path.join(tempRoot, "config.toml");
  const alias = path.join(tempRoot, "alias");
  const original = path.join(tempRoot, "first");
  const changed = path.join(tempRoot, "second");
  await mkdir(original);
  await mkdir(changed);
  await symlink(original, alias, "junction");
  await writeFile(config, "threads = 8\n");
  const settings = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  const pick = await apiFetch(baseURL, "/api/path/pick", { body: { kind: "directory", newRoot: true, selection: alias } });
  assert.equal(pick.status, 200);
  const picked = await pick.json();
  assert.equal(picked.path, alias);
  assert.equal(picked.canonicalPath, await realpath(original));
  assert.equal(await readFile(config, "utf8"), "threads = 8\n");

  await unlink(alias);
  await symlink(changed, alias, "junction");
  const add = (confirmedCanonicalPath) => apiFetch(baseURL, "/api/next/settings/allowed-roots", {
    body: { action: "add", folder: picked.path, confirmedCanonicalPath, expected: settings.allowedRoots,
      path: settings.path, target: settings.target },
  });
  assert.equal((await add(undefined)).status, 400);
  assert.equal((await add(picked.canonicalPath)).status, 409);
  assert.equal(await readFile(config, "utf8"), "threads = 8\n");
  const confirmedTarget = await realpath(changed);
  const added = await add(confirmedTarget);
  assert.equal(added.status, 200);
  assert.deepEqual((await added.json()).allowedRoots, [confirmedTarget]);
});

test("#2645: relatedness and /api/file-state refuse or skip reading online-only files", async (t) => {
  const token = "fixture-cli-online-only-read";
  const outputs = [];
  let roots = [];
  const upstream = await listenTestServer(t, (request, response) => {
    if (request.headers.authorization !== `Bearer ${token}`) return response.writeHead(401).end();
    const data = request.url === "/v1" ? { allowed_paths: roots } : {
      id: "compare", op: "ancestry/relate", status: "succeeded", result: { outputs },
    };
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(data));
  });
  const onlineOnlyFiles = new Set();
  const checkedPaths = [];
  const { baseURL, tempRoot } = await withTestServer(t, {
    manifest: { ...testManifest(), id: "wgs-extract" },
    jobServer: { activeAddress: () => ({ url: `http://127.0.0.1:${upstream.address().port}/v1`, token }) },
    isOnlineOnlyPath: async (filePath) => {
      checkedPaths.push(filePath);
      return onlineOnlyFiles.has(filePath);
    },
  });
  const canonical = await realpath(tempRoot);
  const root = path.join(canonical, "allowed");
  roots = [root];
  await mkdir(root);
  const pairsFile = path.join(root, "relate.pairs.tsv");
  const pairs = "sample_a\tsample_b\trelatedness\nfirst\tsecond\t0.5\n";
  const mtime = new Date("2026-12-05T15:04:00Z");
  await writeFile(pairsFile, pairs);
  await utimes(pairsFile, mtime, mtime);
  outputs.push({ path: pairsFile, role: "relate_pairs", exists: true, size_bytes: Buffer.byteLength(pairs), mtime: mtime.toISOString() });
  onlineOnlyFiles.add(pairsFile);

  if (process.platform !== "win32") {
    await chmod(pairsFile, 0o000);
    t.after(() => chmod(pairsFile, 0o644).catch(() => {}));
  }

  const blocked = await apiFetch(baseURL, "/api/next/jobs/compare/relatedness");
  assert.equal(blocked.status, 409);
  assert.match(await blocked.text(), /Make relate\.pairs\.tsv available on this device first\./);
  assert.ok(checkedPaths.includes(pairsFile));

  // Classic /api/file-state skips content inspection for online-only genome files.
  const vcf = path.join(root, "cloud.g.vcf");
  await writeFile(vcf, "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t1\t.\tA\t<NON_REF>\t.\t.\tEND=10\n");
  onlineOnlyFiles.add(vcf);
  if (process.platform !== "win32") {
    await chmod(vcf, 0o000);
    t.after(() => chmod(vcf, 0o644).catch(() => {}));
  }
  const fileStateRes = await apiFetch(baseURL, "/api/file-state", {
    body: { context: { fieldValues: { vcf_input: vcf } } },
  });
  assert.equal(fileStateRes.status, 200);
  const { values } = await fileStateRes.json();
  assert.equal(values["vcf_input.exists"], "true");
  assert.equal(values["vcf_input.isGvcf"], "false");
  assert.equal(values["vcf_input.isBgzf"], "false");
  assert.ok(checkedPaths.includes(vcf));

  // Symlinked path probes the actual target's online-only state instead of the link.
  if (process.platform !== "win32") {
    const linkVcf = path.join(root, "link.g.vcf");
    await symlink(vcf, linkVcf);
    checkedPaths.length = 0;
    const linkRes = await apiFetch(baseURL, "/api/file-state", {
      body: { context: { fieldValues: { vcf_input: linkVcf } } },
    });
    assert.equal(linkRes.status, 200);
    const linkValues = (await linkRes.json()).values;
    assert.equal(linkValues["vcf_input.exists"], "true");
    assert.equal(linkValues["vcf_input.isGvcf"], "false");
    assert.equal(linkValues["vcf_input.isBgzf"], "false");
    assert.ok(checkedPaths.includes(vcf));
  }

  // Relatedness maps open-time and read-time EDEADLK to HTTP 409 when eviction races the probe.
  onlineOnlyFiles.delete(pairsFile);
  if (process.platform !== "win32") {
    await chmod(pairsFile, 0o644);
  }
  const { open: fsOpen } = await import("node:fs/promises");
  t.after(() => setNoRecallOpenerForTest(undefined));

  setNoRecallOpenerForTest(async () => {
    throw Object.assign(new Error("dataless open refused"), { code: "EDEADLK" });
  });
  const openDeadlk = await apiFetch(baseURL, "/api/next/jobs/compare/relatedness");
  assert.equal(openDeadlk.status, 409);
  assert.match(await openDeadlk.text(), /Make relate\.pairs\.tsv available on this device first\./);

  setNoRecallOpenerForTest(async (filePath, flags) => {
    const realHandle = await fsOpen(filePath, flags);
    return {
      stat: (opts) => realHandle.stat(opts),
      read: async () => {
        throw Object.assign(new Error("dataless read refused"), { code: "EDEADLK" });
      },
      close: () => realHandle.close(),
    };
  });
  const readDeadlk = await apiFetch(baseURL, "/api/next/jobs/compare/relatedness");
  assert.equal(readDeadlk.status, 409);
  assert.match(await readDeadlk.text(), /Make relate\.pairs\.tsv available on this device first\./);
  setNoRecallOpenerForTest(undefined);
});

test("#2647: open-bundle-workspace and result/open launch detached without processManager tracking", async (t) => {
  const childProcess = await import("node:child_process");
  const { syncBuiltinESMExports } = await import("node:module");
  const { createProcessManager } = await import("../dist/web/src/server/process-runner.js");
  const { systemOpener } = await import("../dist/web/src/server/result-paths.js");
  const realSpawn = childProcess.default.spawn;
  const spawned = [];
  const openerCalls = [];
  const mockSpawn = t.mock.method(childProcess.default, "spawn", (program, args, options) => {
    if (program === systemOpener()) {
      openerCalls.push({ program, args, options });
      // Simulate an opener/file manager that stays alive after launching (bounded safety lifetime;
      // use tmpdir() as cwd so the mock child never locks tempRoot on Windows, while openerCalls still
      // asserts the production call passed detached: true, stdio: "ignore", and windowsHide: false).
      const child = realSpawn(process.execPath, ["-e", "setTimeout(() => {}, 10_000)"], {
        ...options,
        cwd: tmpdir(),
        detached: false,
        windowsHide: true,
      });
      spawned.push(child);
      return child;
    }
    return realSpawn(program, args, options);
  });
  syncBuiltinESMExports();
  const isAlive = (pid) => {
    try {
      process.kill(pid, 0);
      return true;
    } catch (error) {
      return error.code === "EPERM";
    }
  };
  // Register BEFORE withTestServer because node:test t.after() runs FIFO — terminate mock children before closing/cleaning up.
  t.after(async () => {
    mockSpawn.mock.restore();
    syncBuiltinESMExports();
    for (const child of spawned) {
      if (child.pid != null && isAlive(child.pid)) {
        try {
          child.kill(process.platform === "win32" ? undefined : "SIGKILL");
        } catch {
          // Already exited.
        }
      }
      if (child.exitCode === null && child.signalCode === null) {
        await Promise.race([
          once(child, "exit"),
          new Promise((resolve) => setTimeout(resolve, 2_000).unref()),
        ]).catch(() => {});
      }
    }
    const deadline = Date.now() + 2_000;
    while (Date.now() < deadline && spawned.some((child) => child.pid != null && isAlive(child.pid))) {
      await new Promise((resolve) => setTimeout(resolve, 25));
    }
  });

  const manager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });
  let runProcessCalls = 0;
  const { baseURL, context, tempRoot } = await withTestServer(t, {
    launchExternalProcess: undefined,
    runProcess(executable, args, options) {
      runProcessCalls += 1;
      return manager.runProcess(executable, args, options);
    },
  });
  context.manifest.resultDocument = { format: "wgsextract.result/1", executables: ["tool"], arguments: ["--json"] };
  const report = path.join(tempRoot, "report.html");
  await writeFile(report, "<h1>ok</h1>");
  const document = { schema: "wgsextract.result/1", status: "ok", outputs: [{ path: report, role: "report" }] };
  const originalRunProcess = context.runProcess;
  context.runProcess = (executable, args, options) => {
    if (executable === "tool") {
      return Promise.resolve({ exitCode: 0, stdout: JSON.stringify(document), stderr: "" });
    }
    return originalRunProcess(executable, args, options);
  };

  await readNDJSON(await apiFetch(baseURL, "/api/run/stream", {
    body: { action: { pageID: "main", sectionID: "run", actionID: "run" }, context: runContext },
  }));

  const workspaceOpen = await fetch(`${baseURL}/api/open-bundle-workspace`, {
    method: "POST",
    signal: AbortSignal.timeout(3000),
    headers: { connection: "close", "x-gfc-token": apiToken, "content-type": "application/json" },
    body: JSON.stringify({}),
  });
  assert.equal(workspaceOpen.status, 200);
  await workspaceOpen.text();
  const resultOpen = await fetch(`${baseURL}/api/result/open`, {
    method: "POST",
    signal: AbortSignal.timeout(3000),
    headers: { connection: "close", "x-gfc-token": apiToken, "content-type": "application/json" },
    body: JSON.stringify({ path: report, reveal: false }),
  });
  assert.equal(resultOpen.status, 200);
  await resultOpen.text();
  assert.equal(runProcessCalls, 0, "open/reveal must not route through processManager.runProcess");
  assert.equal(openerCalls.length, 2);
  for (const call of openerCalls) {
    assert.equal(call.options.detached, true);
    assert.equal(call.options.stdio, "ignore");
    assert.equal(call.options.windowsHide, false);
  }
  await manager.terminateAllProcesses();
  for (const child of spawned) {
    assert.ok(child.pid != null && isAlive(child.pid), "terminateAllProcesses must not kill externally opened apps");
  }
});

after(async () => {
  const dumpPath = process.env.WGSE_TEST_HANDLE_DUMP;
  const writeDiag = (msg) => {
    if (dumpPath) {
      try {
        appendFileSync(dumpPath, `${msg}\n`, "utf8");
      } catch {
        // Best-effort diagnostic file.
      }
    }
  };
  const describeHandles = () => (typeof process._getActiveHandles === "function"
    ? process._getActiveHandles().map((handle) => {
        const name = handle?.constructor?.name ?? typeof handle;
        if (name === "Server" || name === "TCPServerWrap") {
          return `${name}(listening=${Boolean(handle.listening)} addr=${JSON.stringify(handle.address?.() ?? null)} test=${JSON.stringify(liveTestServers.get(handle) ?? null)})`;
        }
        if (name === "Socket" || name === "TCPSocketWrap") {
          return `${name}(local=${handle.localAddress ?? ""}:${handle.localPort ?? ""} remote=${handle.remoteAddress ?? ""}:${handle.remotePort ?? ""} destroyed=${Boolean(handle.destroyed)})`;
        }
        if (name === "ChildProcess") {
          return `${name}(pid=${handle.pid ?? ""} exit=${handle.exitCode ?? ""})`;
        }
        return name;
      })
    : []);
  writeDiag(
    `AFTER_ENTERED resources=${JSON.stringify(process.getActiveResourcesInfo())} handles=${JSON.stringify(describeHandles())} liveServers=${JSON.stringify([...liveTestServers.values()])}`,
  );
  // Destroy Node's global undici fetch() client keep-alive pool after all tests finish;
  // .close() waits indefinitely on unconsumed bodies, while .destroy() tears down pooled client sockets.
  const globalDispatcher = globalThis[Symbol.for("undici.globalDispatcher.1")];
  if (globalDispatcher && typeof globalDispatcher.destroy === "function") {
    await globalDispatcher.destroy().catch(() => {});
  }
  assert.deepEqual(
    Object.keys(globalAgent.sockets),
    [],
    "routes.test.mjs must not leave active sockets in http.globalAgent",
  );
  assert.deepEqual(
    [...liveTestServers.values()],
    [],
    "routes.test.mjs left unclosed test servers behind",
  );
  writeDiag(
    `AFTER_DONE resources=${JSON.stringify(process.getActiveResourcesInfo())} handles=${JSON.stringify(describeHandles())}`,
  );
  // If any handle still keeps the worker alive after all tests finish, write exact libuv handles to the
  // runner's unbuffered dump file so CI prints them even when node --test buffers worker stderr.
  const dumpHandles = setTimeout(() => {
    const requests = typeof process._getActiveRequests === "function"
      ? process._getActiveRequests().map((req) => req?.constructor?.name ?? typeof req)
      : [];
    const line = `ROUTES_POST_AFTER_HANDLES: ${JSON.stringify({ resources: process.getActiveResourcesInfo(), handles: describeHandles(), requests })}`;
    writeDiag(line);
    console.error(line);
  }, 5_000);
  dumpHandles.unref();
});
