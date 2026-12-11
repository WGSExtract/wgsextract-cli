import assert from "node:assert/strict";
import { mkdir, mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { dataEnvironment } from "./workspace-fixture.mjs";

const { createRequestHandler } = await import("../dist/web/src/server/routes.js");
const { appSettingsPath } = await import("../dist/web/src/server/workspace-location.js");
const { systemNetworkCost } = await import("../dist/web/src/server/network-cost/detector.js");

const apiToken = "allowed-roots-restart-test-token-0123456789";

function wgsManifest() {
  return {
    id: "wgs-extract",
    displayName: "WGS Extract",
    pages: [{
      id: "settings",
      title: "Settings",
      sections: [{
        id: "paths",
        controls: [{
          id: "wgs_settings",
          kind: "configEditor",
          label: "Settings",
          configFile: { path: "{{usersWorkspace}}/config.toml" },
          settings: [{ id: "keep_awake", key: "keep_awake", kind: "toggle", value: false }],
        }],
      }],
    }],
  };
}

async function startSettingsServer(t, jobServer) {
  t.mock.method(systemNetworkCost, "detect", async () => "unconstrained");
  const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-allowed-roots-restart-"));
  for (const [key, value] of Object.entries(dataEnvironment(tempRoot))) {
    const previous = process.env[key];
    process.env[key] = value;
    t.after(() => {
      if (previous === undefined) delete process.env[key];
      else process.env[key] = previous;
    });
  }
  t.after(() => rm(tempRoot, { force: true, recursive: true, maxRetries: 5, retryDelay: 100 }));
  await mkdir(path.dirname(appSettingsPath()), { recursive: true });
  await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "deferred" }));
  const manifest = wgsManifest();
  const handle = createRequestHandler({
    addDevReloadClient() {},
    apiToken,
    bundleRoot: tempRoot,
    defaultLocale: "en",
    distRoot: tempRoot,
    dynamicActions: new Map(),
    enableDevReload: false,
    jobServer,
    localizedBundleLoader: { async load() { return { manifest, labels: {} }; } },
    manifest,
    maxBodyBytes: 1_048_576,
    repoRoot: tempRoot,
    runProcess: async () => ({ exitCode: 0, stdout: "", stderr: "" }),
    shutdown() {},
    sourceBundleRoot: tempRoot,
    webRoot: tempRoot,
  });
  const server = createServer(handle);
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return { baseURL: `http://127.0.0.1:${server.address().port}`, tempRoot };
}

function apiFetch(baseURL, route, { body, method } = {}) {
  return fetch(`${baseURL}${route}`, {
    method: method ?? (body === undefined ? "GET" : "POST"),
    headers: {
      "x-gfc-token": apiToken,
      ...(body === undefined ? {} : { "content-type": "application/json" }),
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
}

/**
 * Gives the bridge time to see a renderer disconnect, or a waiting allowed-folder restart time to stop the
 * server if the gate were broken. Correct code passes however long this takes; the exhaustive orderings
 * are in job-admission-gate.test.mjs.
 */
function giveRestartAChance() {
  return new Promise((resolve) => setTimeout(resolve, 40));
}

test("#2254: allowed-roots gates /v1/library/suggest comparisons while keeping DELETE cancellation unblocked", async (t) => {
  let holdSuggest = undefined;
  let suggestEntered = undefined;
  let cancelledId = undefined;
  let jobsChecked = false;
  const suggestGenerations = [];

  const startUpstream = async (generation, token) => {
    const srv = createServer((request, response) => {
      if (request.headers.authorization !== `Bearer ${token}`) return response.writeHead(401).end();
      response.setHeader("content-type", "application/json");
      if (request.method === "GET" && request.url === "/v1/jobs") {
        jobsChecked = true;
        return response.end(JSON.stringify({ jobs: [] }));
      }
      if (request.method === "POST" && request.url === "/v1/library/suggest") {
        suggestGenerations.push(generation);
        suggestEntered?.();
        const respond = () => response.end(JSON.stringify({
          status: cancelledId ? "insufficient_data" : "ready",
          reason: cancelledId ? "cancelled" : undefined,
          compared: 1,
          matches: [],
        }));
        if (holdSuggest) void holdSuggest.promise.then(respond);
        else respond();
        return;
      }
      if (request.method === "DELETE" && request.url?.startsWith("/v1/library/suggest?id=")) {
        cancelledId = new URL(request.url, "http://127.0.0.1").searchParams.get("id");
        holdSuggest?.resolve();
        return response.end(JSON.stringify({ ok: true }));
      }
      response.writeHead(404).end("{}");
    });
    t.after(() => srv.close());
    await new Promise((resolve) => srv.listen(0, "127.0.0.1", resolve));
    return { url: `http://127.0.0.1:${srv.address().port}/v1`, token };
  };

  const gen1 = await startUpstream(1, "suggest-tok-1");
  const gen2 = await startUpstream(2, "suggest-tok-2");
  let current = gen1;
  let stopCount = 0;
  const jobServer = {
    activeAddress: () => current,
    stop: async (onlyAddress) => {
      if (onlyAddress && current !== onlyAddress) return;
      stopCount += 1;
      current = undefined;
    },
    address: async () => {
      current ??= gen2;
      return current;
    },
  };
  const { baseURL, tempRoot } = await startSettingsServer(t, jobServer);
  const folder = path.join(tempRoot, "suggest-folder");
  await mkdir(folder);
  const initial = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();

  // Start a comparison, then trigger allowed-roots while it runs.
  holdSuggest = Promise.withResolvers();
  const entered = Promise.withResolvers();
  suggestEntered = entered.resolve;
  const suggestReq = apiFetch(baseURL, "/v1/library/suggest", {
    body: { root: "root", path: "sample.vcf.gz", id: "11111111-1111-4111-8111-111111111111" },
  });
  await entered.promise;

  const rootsReq = apiFetch(baseURL, "/api/next/settings/allowed-roots", {
    body: { action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: initial.allowedRoots, path: initial.path, target: initial.target },
  });
  await giveRestartAChance();
  assert.equal(jobsChecked, false, "allowed-roots must not inspect/stop the server mid-comparison");
  assert.equal(stopCount, 0, "server must not stop while /v1/library/suggest is running");

  // DELETE /v1/library/suggest must still reach the CLI even while allowed-roots waits on the gate.
  const cancelRes = await apiFetch(baseURL, "/v1/library/suggest?id=11111111-1111-4111-8111-111111111111", {
    method: "DELETE",
  });
  assert.equal(cancelRes.status, 200);
  assert.equal(cancelledId, "11111111-1111-4111-8111-111111111111");

  const [suggestRes, rootsRes] = await Promise.all([suggestReq, rootsReq]);
  assert.equal(suggestRes.status, 200);
  assert.equal(rootsRes.status, 200);
  assert.equal((await rootsRes.json()).rootsRestartRequired, false);
  assert.equal(stopCount, 1, "server restarts cleanly after the comparison finishes");
  assert.deepEqual(suggestGenerations, [1]);
});

test("#2254: allowed-roots waits for runJob, referenceJob and checkNextTools result reads after jobs turn terminal", async (t) => {
  const { runActionPreferringServer } = await import("../dist/web/src/server/job-server-action.js");
  const { checkNextTools } = await import("../dist/web/src/server/next-tool-check.js");
  const cliToken = "reader-lease-token";
  let serverStopped = false;
  let holdGetJob = undefined;
  let getJobEntered = undefined;
  let jobCounter = 0;
  const jobs = new Map();

  const upstream = createServer((request, response) => {
    if (serverStopped) return request.socket.destroy();
    if (request.headers.authorization !== `Bearer ${cliToken}`) return response.writeHead(401).end();
    if (request.method === "GET" && request.url === "/v1/jobs") {
      response.setHeader("content-type", "application/json");
      return response.end(JSON.stringify({ jobs: [...jobs.values()] }));
    }
    if (request.method === "POST" && request.url?.startsWith("/v1/ops/")) {
      const op = request.url.slice("/v1/ops/".length).split("?", 1)[0];
      const id = `job-${++jobCounter}`;
      const details = op === "deps/list"
        ? { tools: [{ name: "WGSExtract-cli", group: "mandatory", path: "/usr/bin/wgse", version: "0.9.0" }] }
        : op === "ref/status"
          ? {
            referenceLibrary: { path: "/refs", exists: true },
            referenceGenomeLibrary: { path: "/refs/genomes", available: false },
          }
          : op === "ref/library-list"
            ? { entries: [] }
            : { ok: true };
      // Immediately record the job as terminal so /v1/jobs reports idle before followJob/getJob finish.
      jobs.set(id, { id, op, status: "succeeded", exit_code: 0, result: { details } });
      response.writeHead(202, { "content-type": "application/json" });
      return response.end(JSON.stringify({ id, op, status: "queued" }));
    }
    const eventsMatch = request.url?.match(/^\/v1\/jobs\/([^/]+)\/events$/);
    if (request.method === "GET" && eventsMatch) {
      response.writeHead(200, { "content-type": "text/event-stream" });
      response.end(`event: status\ndata: ${JSON.stringify({ status: "succeeded" })}\n\n`);
      return;
    }
    const logMatch = request.url?.match(/^\/v1\/jobs\/([^/]+)\/log/);
    if (request.method === "GET" && logMatch) {
      response.writeHead(200, { "content-type": "text/plain" });
      return response.end("done\n");
    }
    const getMatch = request.url?.match(/^\/v1\/jobs\/([^/]+)$/);
    if (request.method === "GET" && getMatch) {
      const record = jobs.get(getMatch[1]);
      if (!record) return response.writeHead(404).end("{}");
      const respond = () => {
        if (serverStopped) return request.socket.destroy();
        response.writeHead(200, { "content-type": "application/json" });
        response.end(JSON.stringify(record));
      };
      if (holdGetJob) {
        getJobEntered?.();
        void holdGetJob.promise.then(respond);
      } else {
        respond();
      }
      return;
    }
    response.writeHead(404).end("{}");
  });
  t.after(() => upstream.close());
  await new Promise((resolve) => upstream.listen(0, "127.0.0.1", resolve));

  const freshAddress = () => ({ url: `http://127.0.0.1:${upstream.address().port}/v1`, token: cliToken });
  let current = freshAddress();
  let stopCount = 0;
  const jobServer = {
    activeAddress: () => current,
    stop: async (onlyAddress) => {
      if (onlyAddress && current !== onlyAddress) return;
      stopCount += 1;
      serverStopped = true;
      current = undefined;
    },
    address: async () => {
      if (!current) {
        serverStopped = false;
        current = freshAddress();
      }
      return current;
    },
  };
  const { baseURL, tempRoot } = await startSettingsServer(t, jobServer);
  const initial = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();
  let expectedRoots = initial.allowedRoots;
  const addFolder = async (name) => {
    const folder = path.join(tempRoot, name);
    await mkdir(folder);
    const res = await apiFetch(baseURL, "/api/next/settings/allowed-roots", {
      body: { action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: expectedRoots, path: initial.path, target: initial.target },
    });
    assert.equal(res.status, 200);
    const body = await res.json();
    expectedRoots = body.allowedRoots;
    return body;
  };

  // 1. Classic runActionPreferringServer (runJob) must finish getJob + jobLog before stop() fires.
  holdGetJob = Promise.withResolvers();
  let entered = Promise.withResolvers();
  getJobEntered = entered.resolve;
  const classicRun = runActionPreferringServer(
    { id: "classic", title: "Classic", serverOperation: { operation: "qc/info", parameters: {} } },
    {},
    undefined,
    tempRoot,
    async () => { throw new Error("should not fall back"); },
    jobServer,
  );
  await entered.promise;
  const rootsAfterClassic = addFolder("classic-folder");
  await giveRestartAChance();
  assert.equal(stopCount, 0, "must not stop server while runJob is reading final getJob/jobLog");
  holdGetJob.resolve();
  holdGetJob = undefined;
  getJobEntered = undefined;
  const [classicResult, classicRootsBody] = await Promise.all([classicRun, rootsAfterClassic]);
  assert.equal(classicResult.exitCode, 0);
  assert.match(classicResult.stdout, /done/);
  assert.equal(classicRootsBody.rootsRestartRequired, false);
  assert.equal(stopCount, 1);

  // 2. checkNextTools must finish getJob before stop() fires.
  holdGetJob = Promise.withResolvers();
  entered = Promise.withResolvers();
  getJobEntered = entered.resolve;
  const toolsCheck = checkNextTools(jobServer, false);
  await entered.promise;
  const rootsAfterTools = addFolder("tools-folder");
  await giveRestartAChance();
  assert.equal(stopCount, 1, "must not stop server while checkNextTools is reading final getJob");
  holdGetJob.resolve();
  holdGetJob = undefined;
  getJobEntered = undefined;
  const [toolsResult, toolsRootsBody] = await Promise.all([toolsCheck, rootsAfterTools]);
  assert.equal(toolsResult.status, "ok");
  assert.equal(toolsResult.cliVersion, "0.9.0");
  assert.equal(toolsRootsBody.rootsRestartRequired, false);
  assert.equal(stopCount, 2);

  // 3. referenceJob (/api/next/references) must finish getJob before stop() fires.
  holdGetJob = Promise.withResolvers();
  entered = Promise.withResolvers();
  getJobEntered = entered.resolve;
  const refsReq = apiFetch(baseURL, "/api/next/references", { body: {} });
  await entered.promise;
  const rootsAfterRefs = addFolder("refs-folder");
  await giveRestartAChance();
  assert.equal(stopCount, 2, "must not stop server while referenceJob is reading final getJob");
  holdGetJob.resolve();
  holdGetJob = undefined;
  getJobEntered = undefined;
  const [refsRes, refsRootsBody] = await Promise.all([refsReq, rootsAfterRefs]);
  assert.equal(refsRes.status, 200);
  assert.equal(refsRootsBody.rootsRestartRequired, false);
  assert.equal(stopCount, 3);
});

test("#2254: renderer disconnect during submission POST keeps admission gate held until CLI acknowledges or rejects", async (t) => {
  const cliToken = "disconnect-gate-token";
  let listedJobs = [];
  let holdSubmission = undefined;
  let submissionEntered = undefined;
  let jobsCheckedEarly = false;
  let submissionOutcome = "accept";

  const upstream = createServer((request, response) => {
    if (request.headers.authorization !== `Bearer ${cliToken}`) return response.writeHead(401).end();
    response.setHeader("content-type", "application/json");
    if (request.method === "GET" && request.url === "/v1/jobs") {
      jobsCheckedEarly = true;
      return response.end(JSON.stringify({ jobs: listedJobs }));
    }
    if (request.method === "POST" && request.url === "/v1/ops/quick") {
      submissionEntered?.();
      const respond = () => {
        if (submissionOutcome === "accept") {
          listedJobs = [{ id: "admitted-after-disconnect", status: "running" }];
          response.writeHead(202).end(JSON.stringify({ id: "admitted-after-disconnect", status: "running" }));
        } else {
          response.writeHead(400).end(JSON.stringify({ error: { code: "usage", message: "invalid" } }));
        }
      };
      if (holdSubmission) void holdSubmission.promise.then(respond);
      else respond();
      return;
    }
    response.writeHead(404).end("{}");
  });
  t.after(() => upstream.close());
  await new Promise((resolve) => upstream.listen(0, "127.0.0.1", resolve));

  const freshAddress = () => ({ url: `http://127.0.0.1:${upstream.address().port}/v1`, token: cliToken });
  let current = freshAddress();
  let stopCount = 0;
  const jobServer = {
    activeAddress: () => current,
    stop: async (onlyAddress) => {
      if (onlyAddress && current !== onlyAddress) return;
      stopCount += 1;
      current = undefined;
    },
    address: async () => {
      current ??= freshAddress();
      return current;
    },
  };
  const { baseURL, tempRoot } = await startSettingsServer(t, jobServer);
  const folder = path.join(tempRoot, "disconnect-folder");
  await mkdir(folder);
  const initial = await (await apiFetch(baseURL, "/api/next/settings", { body: {} })).json();

  const sendAndDisconnect = async () => {
    const body = JSON.stringify({ sample: "x" });
    const req = httpRequest(baseURL, {
      path: "/v1/ops/quick",
      method: "POST",
      headers: {
        "x-gfc-token": apiToken,
        "content-type": "application/json",
        "content-length": Buffer.byteLength(body),
      },
    });
    req.on("error", () => {});
    req.end(body);
    return req;
  };

  // Case 1: renderer disconnects after POST reaches CLI, and CLI then admits the job into _jobs.
  holdSubmission = Promise.withResolvers();
  let entered = Promise.withResolvers();
  submissionEntered = entered.resolve;
  jobsCheckedEarly = false;
  submissionOutcome = "accept";
  const clientReq1 = await sendAndDisconnect();
  await entered.promise;
  clientReq1.destroy();
  await giveRestartAChance();

  const roots1 = apiFetch(baseURL, "/api/next/settings/allowed-roots", {
    body: { action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: initial.allowedRoots, path: initial.path, target: initial.target },
  });
  await giveRestartAChance();
  assert.equal(jobsCheckedEarly, false, "gate must stay held after client disconnect until CLI replies");
  assert.equal(stopCount, 0);

  // CLI finishes admission (adds job to _jobs and replies 202); restart now sees the running job and defers.
  holdSubmission.resolve();
  holdSubmission = undefined;
  submissionEntered = undefined;
  const roots1Body = await (await roots1).json();
  assert.equal(roots1Body.rootsRestartRequired, true);
  assert.equal(stopCount, 0, "must not stop server when disconnected submission was admitted");

  // Case 2: renderer disconnects after POST reaches CLI, and CLI rejects delivery (400).
  listedJobs = [];
  holdSubmission = Promise.withResolvers();
  entered = Promise.withResolvers();
  submissionEntered = entered.resolve;
  jobsCheckedEarly = false;
  submissionOutcome = "reject";
  const clientReq2 = await sendAndDisconnect();
  await entered.promise;
  clientReq2.destroy();
  await giveRestartAChance();

  const apply2 = apiFetch(baseURL, "/api/next/settings/allowed-roots", {
    body: { action: "apply", path: initial.path, target: initial.target },
  });
  await giveRestartAChance();
  assert.equal(jobsCheckedEarly, false, "gate must stay held after client disconnect until CLI rejects");
  assert.equal(stopCount, 0);

  holdSubmission.resolve();
  holdSubmission = undefined;
  submissionEntered = undefined;
  const apply2Body = await (await apply2).json();
  assert.equal(apply2Body.rootsRestartRequired, false);
  assert.equal(stopCount, 1, "server restarts cleanly once CLI rejects delivery");
});
