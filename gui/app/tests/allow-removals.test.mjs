import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { parse as parseToml } from "smol-toml";
import { dataEnvironment } from "./workspace-fixture.mjs";

const { cliRemovalArguments, readAllowRemovals } = await import("../dist/web/src/server/allow-removals.js");
const { createJobServer } = await import("../dist/web/src/server/job-server.js");
const { createRequestHandler } = await import("../dist/web/src/server/routes.js");
const { appSettingsPath } = await import("../dist/web/src/server/workspace-location.js");
const { systemNetworkCost } = await import("../dist/web/src/server/network-cost/detector.js");

const token = "allow-removals-test-token-0123456789abcdefgh";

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

async function startSettingsServer(t, { activeAddress, hostnames = [], jobServer } = {}) {
  t.mock.method(systemNetworkCost, "detect", async () => "unconstrained");
  const root = await mkdtemp(path.join(tmpdir(), "wgse-allow-removals-"));
  for (const [key, value] of Object.entries(dataEnvironment(root))) {
    const previous = process.env[key];
    process.env[key] = value;
    t.after(() => {
      if (previous === undefined) delete process.env[key];
      else process.env[key] = previous;
    });
  }
  t.after(() => rm(root, { force: true, recursive: true, maxRetries: 5, retryDelay: 100 }));
  await mkdir(path.dirname(appSettingsPath()), { recursive: true });
  await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "deferred" }));

  const manifest = wgsManifest();
  let currentActive = activeAddress;
  const context = {
    addDevReloadClient() {},
    apiToken: token,
    bundleRoot: root,
    defaultLocale: "en",
    distRoot: root,
    dynamicActions: new Map(),
    enableDevReload: false,
    hostnames,
    jobServer: jobServer ?? { activeAddress: () => currentActive, address: async () => currentActive, stop() {} },
    localizedBundleLoader: { async load() { return { manifest, labels: {} }; } },
    manifest,
    maxBodyBytes: 65_536,
    repoRoot: root,
    runProcess: async () => ({ exitCode: 0, stdout: "", stderr: "" }),
    shutdown() {},
    sourceBundleRoot: root,
    webRoot: root,
  };
  const server = createServer(createRequestHandler(context)).listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => {
    server.closeAllConnections();
    return new Promise((resolve) => server.close(resolve));
  });
  const port = server.address().port;
  const post = (pathname, body, host = `127.0.0.1:${port}`) => new Promise((resolve, reject) => {
    const payload = JSON.stringify(body);
    const req = httpRequest({
      hostname: "127.0.0.1",
      port,
      path: pathname,
      method: "POST",
      headers: {
        host,
        "content-type": "application/json",
        "content-length": Buffer.byteLength(payload),
        "x-gfc-token": token,
      },
    }, async (res) => {
      try {
        const chunks = [];
        for await (const chunk of res) chunks.push(chunk);
        resolve({ status: res.statusCode, json: JSON.parse(Buffer.concat(chunks).toString("utf8")) });
      } catch (error) {
        reject(error);
      }
    });
    req.on("error", reject);
    req.end(payload);
  });
  return {
    root,
    port,
    context,
    post,
    setActive(next) { currentActive = next; },
  };
}

test("#2195: allow_removals defaults false, persists under [server] in config.toml, and tracks restart state", async (t) => {
  const initialAddress = { url: "http://127.0.0.1:4100/v1", token: "cli", destructiveAllowed: false };
  const app = await startSettingsServer(t, { activeAddress: initialAddress });
  const config = path.join(app.root, "config.toml");
  await writeFile(config, "threads = 8\n\n[server]\nmax_connections = 16\n");

  const initial = await app.post("/api/next/settings", {});
  assert.equal(initial.status, 200);
  assert.equal(initial.json.values.allow_removals, false);
  assert.equal(initial.json.removalsRestartRequired, false);
  assert.equal(initial.json.remote, false);

  const save = (values) => app.post("/api/next/settings/save", {
    path: initial.json.path,
    target: initial.json.target,
    values,
  });

  // Non-boolean values are rejected without modifying config.toml.
  for (const invalid of ["true", 1, null]) {
    assert.equal((await save({ allow_removals: invalid })).status, 400);
  }
  assert.equal(await readAllowRemovals(config), false);

  // Enabling persists [server].allow_removals = true while preserving unrelated keys.
  const enabled = await save({ allow_removals: true });
  assert.equal(enabled.status, 200);
  assert.equal(enabled.json.values.allow_removals, true);
  assert.equal(enabled.json.removalsRestartRequired, true);

  const parsed = parseToml(await readFile(config, "utf8"));
  assert.equal(parsed.threads, 8);
  assert.equal(parsed.server.max_connections, 16);
  assert.equal(parsed.server.allow_removals, true);
  assert.equal(await readAllowRemovals(config), true);

  // Subsequent reads continue to report restart needed until the running server matches.
  const afterEnable = await app.post("/api/next/settings", {});
  assert.equal(afterEnable.json.values.allow_removals, true);
  assert.equal(afterEnable.json.removalsRestartRequired, true);

  // Toggling back to match the running server clears the restart notice.
  const disabled = await save({ allow_removals: false });
  assert.equal(disabled.status, 200);
  assert.equal(disabled.json.values.allow_removals, false);
  assert.equal(disabled.json.removalsRestartRequired, false);
  assert.equal(await readAllowRemovals(config), false);

  // Re-enabling and restarting the job server with destructiveAllowed clears restart notice.
  assert.equal((await save({ allow_removals: true })).json.removalsRestartRequired, true);
  app.setActive({ url: "http://127.0.0.1:4101/v1", token: "cli-2", destructiveAllowed: true });
  const afterRestart = await app.post("/api/next/settings", {});
  assert.equal(afterRestart.json.values.allow_removals, true);
  assert.equal(afterRestart.json.removalsRestartRequired, false);
});

test("#2195: remote/phone sessions are refused (403) when trying to change allow_removals", async (t) => {
  const app = await startSettingsServer(t, { hostnames: ["review.test"] });
  const config = path.join(app.root, "config.toml");
  await writeFile(config, "threads = 4\n");

  const remoteHost = `review.test:${app.port}`;
  const read = await app.post("/api/next/settings", {}, remoteHost);
  assert.equal(read.status, 200);
  assert.equal(read.json.remote, true);
  assert.equal(read.json.values.allow_removals, false);

  const enableAttempt = await app.post("/api/next/settings/save", {
    path: read.json.path,
    target: read.json.target,
    values: { allow_removals: true },
  }, remoteHost);
  assert.equal(enableAttempt.status, 403);
  assert.equal(await readAllowRemovals(config), false);
  assert.equal(await readFile(config, "utf8"), "threads = 4\n");

  // Also refused when trying to turn it off remotely after local enablement.
  await writeFile(config, "threads = 4\n\n[server]\nallow_removals = true\n");
  const disableAttempt = await app.post("/api/next/settings/save", {
    path: read.json.path,
    target: read.json.target,
    values: { allow_removals: false },
  }, remoteHost);
  assert.equal(disableAttempt.status, 403);
  assert.equal(await readAllowRemovals(config), true);
});

test("#2195: cliRemovalArguments and readAllowRemovals fail closed and preserve -- separators", async (t) => {
  assert.deepEqual(cliRemovalArguments(["serve", "--ready-json"], false), ["serve", "--ready-json"]);
  assert.deepEqual(cliRemovalArguments(["serve", "--ready-json"], true), ["serve", "--ready-json", "--allow-destructive"]);
  assert.deepEqual(
    cliRemovalArguments(["serve", "--allow-destructive", "--ready-json"], true),
    ["serve", "--allow-destructive", "--ready-json"],
  );
  assert.deepEqual(
    cliRemovalArguments(["serve", "--ready-json", "--", "tail"], true),
    ["serve", "--ready-json", "--allow-destructive", "--", "tail"],
  );

  const dir = await mkdtemp(path.join(tmpdir(), "wgse-read-removals-"));
  t.after(() => rm(dir, { force: true, recursive: true }));
  assert.equal(await readAllowRemovals(path.join(dir, "missing.toml")), false);
  const badType = path.join(dir, "bad-type.toml");
  await writeFile(badType, '[server]\nallow_removals = "true"\n');
  assert.equal(await readAllowRemovals(badType), false);
  const corrupt = path.join(dir, "corrupt.toml");
  await writeFile(corrupt, "[server\nallow_removals = true\n");
  assert.equal(await readAllowRemovals(corrupt), false);
});

test("#2195: createJobServer passes --allow-destructive only when config.toml opts in", async (t) => {
  const bundleRoot = await mkdtemp(path.join(tmpdir(), "wgse-job-server-removals-"));
  let launchArgs;
  const runProcess = (_executable, args, { onStdout, signal }) => {
    launchArgs = args;
    const destructive = args.includes("--allow-destructive");
    onStdout(JSON.stringify({
      url: "http://127.0.0.1:45678/v1",
      token: "synthetic-token",
      ...(destructive ? { destructive_allowed: true, reference_removal: true } : {}),
    }) + "\n");
    return new Promise((resolve) => {
      signal.addEventListener("abort", () => {
        resolve({ exitCode: 0, signal: null, stdout: "", stderr: "" });
      }, { once: true });
    });
  };
  const configPath = path.join(bundleRoot, "config.toml");
  const jobServer = createJobServer(
    { command: { executable: "wgsextract", arguments: ["serve", "--ready-json"] } },
    bundleRoot,
    runProcess,
    async () => "off",
    { readAllowRemovals: () => readAllowRemovals(configPath) },
  );
  t.after(async () => {
    try {
      await jobServer.stop();
    } finally {
      await rm(bundleRoot, { recursive: true, force: true });
    }
  });

  // Default (no config.toml): no --allow-destructive.
  const defaultAddress = await jobServer.address();
  assert.ok(defaultAddress);
  assert.equal(defaultAddress.destructiveAllowed, false);
  assert.equal(defaultAddress.referenceRemoval, undefined);
  assert.equal(launchArgs.includes("--allow-destructive"), false);

  // Stop, enable in config.toml, start again: passes --allow-destructive and reports destructiveAllowed: true.
  await jobServer.stop();
  await writeFile(configPath, "[server]\nallow_removals = true\n");
  const optedInAddress = await jobServer.address();
  assert.ok(optedInAddress);
  assert.equal(optedInAddress.destructiveAllowed, true);
  assert.equal(optedInAddress.referenceRemoval, true);
  assert.equal(launchArgs.includes("--allow-destructive"), true);
  assert.equal(launchArgs.includes("--network"), true);

  // Stop, disable again: returns to no --allow-destructive.
  await jobServer.stop();
  await writeFile(configPath, "[server]\nallow_removals = false\n");
  const disabledAgain = await jobServer.address();
  assert.ok(disabledAgain);
  assert.equal(disabledAgain.destructiveAllowed, false);
  assert.equal(launchArgs.includes("--allow-destructive"), false);
});

test("#2195: remote/phone sessions cannot remove catalog reference genomes even when allow_removals is enabled", async (t) => {
  const cliToken = "cli-ref-remove-token";
  const expected = "a".repeat(64);
  const library = "/allowed/references";
  const deleted = [];
  const details = new Map([
    ["ref/status", {
      referenceLibrary: { path: library, exists: true },
      referenceGenomeLibrary: { path: `${library}/genomes`, available: true },
      genomes: [],
    }],
    ["ref/library-list", { genomes: [{ code: "hs38", removal_token: expected }] }],
    ["ref/library-delete", { bytes_freed: 42 }],
  ]);
  const cli = createServer((req, res) => {
    const url = new URL(req.url ?? "/", "http://127.0.0.1");
    if (req.method === "POST" && url.pathname.startsWith("/v1/ops/")) {
      const op = url.pathname.slice("/v1/ops/".length);
      const chunks = [];
      req.on("data", (chunk) => chunks.push(chunk));
      req.on("end", () => {
        if (op === "ref/library-delete") deleted.push(JSON.parse(Buffer.concat(chunks).toString("utf8")));
        const id = op.split("/").at(-1);
        res.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ id, status: "running" }));
      });
      return;
    }
    if (url.pathname.endsWith("/events")) {
      res.writeHead(200, { "content-type": "text/event-stream" }).end('data: {"status":"succeeded"}\n\n');
      return;
    }
    const id = url.pathname.split("/").at(-1);
    const result = details.get(id === "library-delete" ? "ref/library-delete" : `ref/${id}`);
    res.writeHead(200, { "content-type": "application/json" }).end(
      JSON.stringify({ id, status: "succeeded", result: { details: result } }),
    );
  }).listen(0, "127.0.0.1");
  await once(cli, "listening");
  t.after(() => {
    cli.closeAllConnections();
    return new Promise((resolve) => cli.close(resolve));
  });

  const activeAddress = {
    url: `http://127.0.0.1:${cli.address().port}/v1`,
    token: cliToken,
    referenceRemoval: true,
    destructiveAllowed: true,
  };
  const app = await startSettingsServer(t, { activeAddress, hostnames: ["phone.test"] });
  const remoteHost = `phone.test:${app.port}`;
  const payload = { confirmed: true, genome: "hs38", library, expected };

  // Phone/remote session sees removalAllowed/resourceRemovalAllowed as false and gets 403 on remove.
  const remoteList = await app.post("/api/next/references", {}, remoteHost);
  assert.equal(remoteList.status, 200);
  assert.equal(remoteList.json.removalAllowed, false);
  assert.equal(remoteList.json.resourceRemovalAllowed, false);

  const remoteRemove = await app.post("/api/next/references/remove", payload, remoteHost);
  assert.equal(remoteRemove.status, 403);
  assert.equal(deleted.length, 0);

  // Local desktop session still sees removalAllowed: true and succeeds.
  const localList = await app.post("/api/next/references", {});
  assert.equal(localList.status, 200);
  assert.equal(localList.json.removalAllowed, true);
  assert.equal(localList.json.resourceRemovalAllowed, true);

  const localRemove = await app.post("/api/next/references/remove", payload);
  assert.equal(localRemove.status, 200);
  assert.equal(localRemove.json.bytes_freed, 42);
  assert.equal(deleted.length, 1);
});

async function startAllowedRootsFixture(t, { cliToken = "removals-restart-sync-token", clearBeforeStopThrow = false } = {}) {
  let listedJobs = [];
  const upstream = createServer((req, res) => {
    if (req.headers.authorization !== `Bearer ${cliToken}`) return res.writeHead(401).end();
    res.setHeader("content-type", "application/json");
    if (req.method === "GET" && req.url === "/v1/jobs") return res.end(JSON.stringify({ jobs: listedJobs }));
    return res.writeHead(404).end("{}");
  }).listen(0, "127.0.0.1");
  await once(upstream, "listening");
  t.after(() => {
    upstream.closeAllConnections();
    return new Promise((resolve) => upstream.close(resolve));
  });

  const makeAddress = (destructiveAllowed) => ({
    url: `http://127.0.0.1:${upstream.address().port}/v1`,
    token: cliToken,
    destructiveAllowed,
  });
  let current = makeAddress(false);
  let stopError;
  let onStopWait;
  let failStart = false;
  let config;
  const jobServer = {
    activeAddress: () => current,
    stop: async (onlyAddress) => {
      if (onlyAddress && current !== onlyAddress) return;
      if (clearBeforeStopThrow) {
        current = undefined;
        if (onStopWait) await onStopWait();
        if (stopError) throw stopError;
        return;
      }
      if (stopError) throw stopError;
      current = undefined;
    },
    address: async () => {
      if (failStart) return undefined;
      current = makeAddress(await readAllowRemovals(config));
      return current;
    },
  };

  const app = await startSettingsServer(t, { jobServer });
  config = path.join(app.root, "config.toml");
  const folder = path.join(app.root, "allowed-folder");
  const secondFolder = path.join(app.root, "second-folder");
  await mkdir(folder);
  await mkdir(secondFolder);
  await writeFile(config, "threads = 4\n");

  const read = () => app.post("/api/next/settings", {});
  const initial = await read();
  assert.equal(initial.status, 200);
  assert.equal(initial.json.removalsRestartRequired, false);

  return {
    config,
    folder,
    secondFolder,
    read,
    save: (values) => app.post("/api/next/settings/save", {
      path: initial.json.path,
      target: initial.json.target,
      values,
    }),
    roots: (payload) => app.post("/api/next/settings/allowed-roots", {
      path: initial.json.path,
      target: initial.json.target,
      ...payload,
    }),
    current: () => current,
    setListedJobs: (jobs) => { listedJobs = jobs; },
    setStopError: (error) => { stopError = error; },
    setOnStopWait: (fn) => { onStopWait = fn; },
    setFailStart: (value) => { failStart = value; },
  };
}

test("#2263: allowed-roots responses clear removalsRestartRequired after a restart and keep it after deferred or failed restarts", async (t) => {
  const fixture = await startAllowedRootsFixture(t);
  const { config, folder, secondFolder, read, save, roots } = fixture;

  // Enable allow_removals, then add an allowed folder on an idle server: restart succeeds and clears the warning.
  assert.equal((await save({ allow_removals: true })).json.removalsRestartRequired, true);
  const liveAdd = await roots({ action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: [] });
  assert.equal(liveAdd.status, 200);
  assert.equal(liveAdd.json.rootsRestartRequired, false);
  assert.equal(liveAdd.json.removalsRestartRequired, false);
  assert.equal(fixture.current()?.destructiveAllowed, true);
  assert.equal((await read()).json.removalsRestartRequired, false);

  // Disabling allow_removals sets the warning; a no-op add does not restart and keeps the warning set.
  assert.equal((await save({ allow_removals: false })).json.removalsRestartRequired, true);
  const noopAdd = await roots({ action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: liveAdd.json.allowedRoots });
  assert.equal(noopAdd.status, 200);
  assert.equal(noopAdd.json.removalsRestartRequired, true);
  assert.equal(fixture.current()?.destructiveAllowed, true);

  // Active job defers the restart: both rootsRestartRequired and removalsRestartRequired remain true.
  fixture.setListedJobs([{ id: "job-1", status: "running" }]);
  const deferredRemove = await roots({ action: "remove", folder: liveAdd.json.allowedRoots[0], expected: liveAdd.json.allowedRoots });
  assert.equal(deferredRemove.status, 200);
  assert.equal(deferredRemove.json.rootsRestartRequired, true);
  assert.equal(deferredRemove.json.removalsRestartRequired, true);

  // Stop failure during Apply now keeps removalsRestartRequired true.
  fixture.setListedJobs([]);
  fixture.setStopError(new Error("stop timed out"));
  const failedStop = await roots({ action: "apply" });
  assert.equal(failedStop.status, 200);
  assert.equal(failedStop.json.rootsRestartRequired, true);
  assert.equal(failedStop.json.rootsRestartFailed, true);
  assert.equal(failedStop.json.removalsRestartRequired, true);
  assert.equal((await read()).json.removalsRestartRequired, true);

  // Replacement startup failure after stop clears activeAddress() still keeps removalsRestartRequired true.
  fixture.setStopError(undefined);
  fixture.setFailStart(true);
  const failedStart = await roots({ action: "apply" });
  assert.equal(failedStart.status, 200);
  assert.equal(failedStart.json.rootsRestartRequired, true);
  assert.equal(failedStart.json.rootsRestartFailed, true);
  assert.equal(failedStart.json.removalsRestartRequired, true);
  assert.equal(fixture.current(), undefined);
  const retryFailed = await roots({ action: "apply" });
  assert.equal(retryFailed.json.rootsRestartFailed, true);
  assert.equal(retryFailed.json.removalsRestartRequired, true);
  assert.equal((await read()).json.removalsRestartRequired, true);

  // Once replacement startup succeeds, Apply now clears both restart flags.
  fixture.setFailStart(false);
  const recovered = await roots({ action: "apply" });
  assert.equal(recovered.status, 200);
  assert.equal(recovered.json.rootsRestartRequired, false);
  assert.equal(recovered.json.rootsRestartFailed, undefined);
  assert.equal(recovered.json.removalsRestartRequired, false);
  assert.equal(fixture.current()?.destructiveAllowed, false);
  assert.equal((await read()).json.removalsRestartRequired, false);

  // Even when allow_removals was changed on disk without going through /save, a failed replacement
  // preserves removalsRestartRequired until Apply now succeeds.
  await writeFile(config, "threads = 4\n\n[server]\nallow_removals = true\n");
  assert.equal((await read()).json.removalsRestartRequired, true);
  fixture.setFailStart(true);
  const externalFailed = await roots({ action: "add", folder: secondFolder, confirmedCanonicalPath: await realpath(secondFolder), expected: [] });
  assert.equal(externalFailed.status, 200);
  assert.equal(externalFailed.json.rootsRestartFailed, true);
  assert.equal(externalFailed.json.removalsRestartRequired, true);
  assert.equal((await read()).json.removalsRestartRequired, true);
  fixture.setFailStart(false);
  const externalRecovered = await roots({ action: "apply" });
  assert.equal(externalRecovered.json.rootsRestartRequired, false);
  assert.equal(externalRecovered.json.removalsRestartRequired, false);
  assert.equal(fixture.current()?.destructiveAllowed, true);
});

test("#2263: timed-out stop that clears activeAddress keeps removalsRestartRequired for disk-edited allow_removals", async (t) => {
  const fixture = await startAllowedRootsFixture(t, {
    cliToken: "removals-stop-timeout-token",
    clearBeforeStopThrow: true,
  });
  const { config, folder, secondFolder, read, roots } = fixture;

  // allow_removals edited on disk before allowed-roots add; stop clears activeAddress then rejects.
  await writeFile(config, "threads = 4\n\n[server]\nallow_removals = true\n");
  assert.equal((await read()).json.removalsRestartRequired, true);
  fixture.setStopError(new Error("Timed out waiting for job server to stop"));

  let releaseStop;
  const stopStarted = new Promise((resolve) => {
    fixture.setOnStopWait(async () => {
      resolve();
      await new Promise((done) => { releaseStop = done; });
    });
  });
  const timedOutAddPromise = roots({ action: "add", folder, confirmedCanonicalPath: await realpath(folder), expected: [] });
  await stopStarted;
  try {
    // While stop is awaiting exit with activeAddress cleared, concurrent settings reads still show the warning.
    assert.equal(fixture.current(), undefined);
    assert.equal((await read()).json.removalsRestartRequired, true);
  } finally {
    releaseStop();
  }

  const timedOutAdd = await timedOutAddPromise;
  fixture.setOnStopWait(undefined);
  assert.equal(timedOutAdd.status, 200);
  assert.equal(timedOutAdd.json.rootsRestartRequired, true);
  assert.equal(timedOutAdd.json.rootsRestartFailed, true);
  assert.equal(timedOutAdd.json.removalsRestartRequired, true);
  assert.equal(fixture.current(), undefined);
  assert.equal((await read()).json.removalsRestartRequired, true);

  // Recovery via Apply now clears both warnings once stop no longer fails.
  fixture.setStopError(undefined);
  const recovered = await roots({ action: "apply" });
  assert.equal(recovered.status, 200);
  assert.equal(recovered.json.rootsRestartRequired, false);
  assert.equal(recovered.json.rootsRestartFailed, undefined);
  assert.equal(recovered.json.removalsRestartRequired, false);
  assert.equal(fixture.current()?.destructiveAllowed, true);
  assert.equal((await read()).json.removalsRestartRequired, false);

  // allow_removals edited on disk while stop is in-flight before rejecting; catch path preserves the warning.
  fixture.setStopError(new Error("Timed out waiting for job server to stop"));
  fixture.setOnStopWait(async () => {
    await writeFile(config, "threads = 4\n\n[server]\nallow_removals = false\n");
  });
  const editedDuringStop = await roots({ action: "add", folder: secondFolder, confirmedCanonicalPath: await realpath(secondFolder), expected: recovered.json.allowedRoots });
  fixture.setOnStopWait(undefined);
  assert.equal(editedDuringStop.status, 200);
  assert.equal(editedDuringStop.json.rootsRestartRequired, true);
  assert.equal(editedDuringStop.json.rootsRestartFailed, true);
  assert.equal(editedDuringStop.json.removalsRestartRequired, true);
  assert.equal(fixture.current(), undefined);
  assert.equal((await read()).json.removalsRestartRequired, true);

  fixture.setStopError(undefined);
  const recoveredAfterEdit = await roots({ action: "apply" });
  assert.equal(recoveredAfterEdit.status, 200);
  assert.equal(recoveredAfterEdit.json.rootsRestartRequired, false);
  assert.equal(recoveredAfterEdit.json.removalsRestartRequired, false);
  assert.equal(fixture.current()?.destructiveAllowed, false);
});

test("#2648: toggling allow_removals before the job server starts does not falsely flag removalsRestartRequired", async (t) => {
  let stopCalls = 0;
  const jobServer = {
    activeAddress: () => undefined,
    address: async () => undefined,
    stop: async () => {
      stopCalls += 1;
    },
  };
  const app = await startSettingsServer(t, { jobServer });
  const config = path.join(app.root, "config.toml");
  await writeFile(config, "threads = 4\n");

  const initial = await app.post("/api/next/settings", {});
  assert.equal(initial.status, 200);
  assert.equal(initial.json.values.allow_removals, false);
  assert.equal(initial.json.removalsRestartRequired, false);

  const save = (values) => app.post("/api/next/settings/save", {
    path: initial.json.path,
    target: initial.json.target,
    values,
  });

  const enabled = await save({ allow_removals: true });
  assert.equal(enabled.status, 200);
  assert.equal(enabled.json.values.allow_removals, true);
  assert.equal(enabled.json.removalsRestartRequired, false);
  assert.equal(stopCalls, 1);

  const afterEnable = await app.post("/api/next/settings", {});
  assert.equal(afterEnable.json.removalsRestartRequired, false);

  const disabled = await save({ allow_removals: false });
  assert.equal(disabled.status, 200);
  assert.equal(disabled.json.values.allow_removals, false);
  assert.equal(disabled.json.removalsRestartRequired, false);
  assert.equal(stopCalls, 2);

  const afterDisable = await app.post("/api/next/settings", {});
  assert.equal(afterDisable.json.removalsRestartRequired, false);
});
