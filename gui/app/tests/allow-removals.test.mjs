import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { dataEnvironment } from "./workspace-fixture.mjs";

const { cliRemovalArguments } = await import("../dist/web/src/server/allow-removals.js");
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

test("#2652: settings no longer expose allow_removals opt-in or restart state", async (t) => {
  const initialAddress = { url: "http://127.0.0.1:4100/v1", token: "cli", destructiveAllowed: true };
  const app = await startSettingsServer(t, { activeAddress: initialAddress });
  const config = path.join(app.root, "config.toml");
  await writeFile(config, "threads = 8\n\n[server]\nmax_connections = 16\n");

  const initial = await app.post("/api/next/settings", {});
  assert.equal(initial.status, 200);
  assert.equal(Object.hasOwn(initial.json.values, "allow_removals"), false);
  assert.equal(Object.hasOwn(initial.json, "removalsRestartRequired"), false);
  assert.equal(initial.json.remote, false);

  const rejectUnknown = await app.post("/api/next/settings/save", {
    path: initial.json.path,
    target: initial.json.target,
    values: { allow_removals: true },
  });
  assert.equal(rejectUnknown.status, 400);
});

test("#2652: remote/phone sessions remain strictly read-only (403) for settings mutations", async (t) => {
  const app = await startSettingsServer(t, { hostnames: ["review.test"] });
  const config = path.join(app.root, "config.toml");
  await writeFile(config, "threads = 4\n");

  const remoteHost = `review.test:${app.port}`;
  const read = await app.post("/api/next/settings", {}, remoteHost);
  assert.equal(read.status, 200);
  assert.equal(read.json.remote, true);

  const saveAttempt = await app.post("/api/next/settings/save", {
    path: read.json.path,
    target: read.json.target,
    values: { keep_awake: true },
  }, remoteHost);
  assert.equal(saveAttempt.status, 403);
  assert.equal(await readFile(config, "utf8"), "threads = 4\n");
});

test("#2652: cliRemovalArguments appends --allow-destructive cleanly and preserves -- separators", () => {
  assert.deepEqual(cliRemovalArguments(["serve", "--ready-json"], false), ["serve", "--ready-json"]);
  assert.deepEqual(cliRemovalArguments(["serve", "--ready-json"], true), ["serve", "--ready-json", "--allow-destructive"]);
  assert.deepEqual(cliRemovalArguments(["serve", "--ready-json"]), ["serve", "--ready-json", "--allow-destructive"]);
  assert.deepEqual(
    cliRemovalArguments(["serve", "--allow-destructive", "--ready-json"], true),
    ["serve", "--allow-destructive", "--ready-json"],
  );
  assert.deepEqual(
    cliRemovalArguments(["serve", "--ready-json", "--", "tail"], true),
    ["serve", "--ready-json", "--allow-destructive", "--", "tail"],
  );
});

test("#2652: createJobServer passes --allow-destructive by default for local desktop WGS Extract CLI", async (t) => {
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
  const jobServer = createJobServer(
    { command: { executable: "wgsextract", arguments: ["serve", "--ready-json"] } },
    bundleRoot,
    runProcess,
    async () => "off",
  );
  t.after(async () => {
    try {
      await jobServer.stop();
    } finally {
      await rm(bundleRoot, { recursive: true, force: true });
    }
  });

  // Local desktop launch passes --allow-destructive without requiring a Settings opt-in or restart.
  const address = await jobServer.address();
  assert.ok(address);
  assert.equal(address.destructiveAllowed, true);
  assert.equal(address.referenceRemoval, true);
  assert.equal(launchArgs.includes("--allow-destructive"), true);
  assert.equal(launchArgs.includes("--network"), true);
});

test("#2195: remote/phone sessions cannot remove catalog reference genomes", async (t) => {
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
