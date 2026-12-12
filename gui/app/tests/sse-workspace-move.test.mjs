import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import fsPromises, { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest } from "node:http";
import { syncBuiltinESMExports } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { PassThrough } from "node:stream";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { dataEnvironment } from "./workspace-fixture.mjs";

const { createRequestHandler } = await import("../dist/web/src/server/routes.js");
const { sendOpenedEventStream } = await import("../dist/web/src/server/routes/job-server.js");
const { appSettingsPath } = await import("../dist/web/src/server/workspace-location.js");
const { withWorkspaceMove } = await import("../dist/web/src/server/workspace-activity.js");
const { systemNetworkCost } = await import("../dist/web/src/server/network-cost/detector.js");

const testsDir = path.dirname(fileURLToPath(import.meta.url));
const workspaceActivityModuleUrl = pathToFileURL(
  path.resolve(testsDir, "../dist/web/src/server/workspace-activity.js")
).href;

const apiToken = "sse-workspace-move-test-token-0123456789abc";
const cliToken = "cli-sse-workspace-move-token";

function waitWithTimeout(promise, ms, label) {
  let timer;
  return Promise.race([
    promise.finally(() => clearTimeout(timer)),
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`Timed out after ${ms}ms waiting for ${label}`)), ms);
    }),
  ]);
}

async function setupFixture(t, cliHandler) {
  t.mock.method(systemNetworkCost, "detect", async () => "unconstrained");
  const root = await mkdtemp(path.join(tmpdir(), "wgse-sse-move-"));
  const envPatch = dataEnvironment(root);
  for (const [key, value] of Object.entries(envPatch)) {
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

  const cli = createServer((req, res) => {
    if (req.headers.authorization !== `Bearer ${cliToken}`) {
      res.writeHead(401).end();
      return;
    }
    cliHandler(req, res);
  }).listen(0, "127.0.0.1");
  await once(cli, "listening");
  t.after(() => {
    cli.closeAllConnections();
    return new Promise((resolve) => cli.close(resolve));
  });

  const manifest = { id: "wgs-extract", displayName: "WGS Extract", pages: [] };
  const address = { url: `http://127.0.0.1:${cli.address().port}/v1`, token: cliToken };
  const context = {
    addDevReloadClient() {},
    apiToken,
    bundleRoot: root,
    defaultLocale: "en",
    distRoot: root,
    dynamicActions: new Map(),
    enableDevReload: false,
    hostnames: [],
    jobServer: { activeAddress: () => address, address: async () => address, stop: async () => {} },
    localizedBundleLoader: { async load() { return { manifest, labels: {} }; } },
    manifest,
    maxBodyBytes: 65_536,
    repoRoot: root,
    runProcess: async () => ({ exitCode: 0, stdout: "", stderr: "" }),
    shutdown() {},
    sourceBundleRoot: root,
    webRoot: root,
  };
  const bridge = createServer(createRequestHandler(context)).listen(0, "127.0.0.1");
  await once(bridge, "listening");
  t.after(() => {
    bridge.closeAllConnections();
    return new Promise((resolve) => bridge.close(resolve));
  });

  return { bridgePort: bridge.address().port, envPatch };
}

function openSse(port, pathname, onChunk) {
  return new Promise((resolve, reject) => {
    const req = httpRequest(
      {
        agent: false,
        hostname: "127.0.0.1",
        port,
        path: pathname,
        method: "GET",
        headers: { "x-gfc-token": apiToken },
      },
      (res) => {
        assert.equal(res.statusCode, 200);
        let buffer = "";
        let ended = false;
        res.setEncoding("utf8");
        res.on("data", (chunk) => {
          buffer += chunk;
          onChunk?.(buffer);
        });
        res.on("end", () => {
          ended = true;
          resolve({ buffer, complete: res.complete, ended });
        });
        res.on("close", () => {
          if (!ended) {
            reject(new Error(`SSE response closed prematurely without graceful end (complete=${String(res.complete)})`));
          }
        });
        res.on("error", reject);
      }
    );
    req.on("error", reject);
    req.end();
  });
}

test("#2648: open /v1/jobs/:id/events SSE stream ends gracefully on workspace move and closes upstream cleanly", async (t) => {
  let markUpstreamClosed;
  const upstreamClosed = new Promise((resolve) => {
    markUpstreamClosed = resolve;
  });
  const { bridgePort } = await setupFixture(t, (req, res) => {
    if (req.url === "/v1/jobs/job-live/events") {
      res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store" });
      res.write("event: progress\ndata: {\"stage\":\"running\"}\n\n");
      res.on("close", () => markUpstreamClosed());
      return;
    }
    res.writeHead(404, { "content-type": "application/json" }).end("{}");
  });

  let onFirstEvent;
  const receivedFirstEvent = new Promise((resolve) => {
    onFirstEvent = resolve;
  });
  const sseDone = openSse(bridgePort, "/v1/jobs/job-live/events", (buffer) => {
    if (buffer.includes("event: progress")) onFirstEvent();
  });

  await waitWithTimeout(receivedFirstEvent, 5_000, "first SSE event");

  let moveRan = false;
  await withWorkspaceMove(async () => {
    moveRan = true;
  });
  assert.equal(moveRan, true);

  const result = await waitWithTimeout(sseDone, 5_000, "graceful SSE EOF");
  assert.equal(result.ended, true);
  assert.equal(result.complete, true);
  assert.match(result.buffer, /event: progress/);
  await waitWithTimeout(upstreamClosed, 5_000, "upstream SSE closure");
});

test("#2648: workspace move racing the lease-release handoff before any SSE event still closes the stream gracefully", async (t) => {
  let markUpstreamOpened;
  const upstreamOpened = new Promise((resolve) => {
    markUpstreamOpened = resolve;
  });
  let markUpstreamClosed;
  const upstreamClosed = new Promise((resolve) => {
    markUpstreamClosed = resolve;
  });

  const { bridgePort } = await setupFixture(t, (req, res) => {
    if (req.url === "/v1/jobs/job-handoff/events") {
      res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store" });
      res.flushHeaders();
      res.on("close", () => markUpstreamClosed());
      markUpstreamOpened();
      return;
    }
    res.writeHead(404, { "content-type": "application/json" }).end("{}");
  });

  const sseDone = openSse(bridgePort, "/v1/jobs/job-handoff/events");
  await waitWithTimeout(upstreamOpened, 5_000, "upstream SSE open");

  // Retry immediately on 409 workspaceMoveBusy so the move acquires the lock
  // at the earliest instant withCurrentWorkspace releases its use marker,
  // before any SSE body event is ever delivered.
  let moveRan = false;
  let attempts = 0;
  while (!moveRan) {
    attempts += 1;
    assert.ok(attempts <= 200, "workspace move must acquire lock once SSE lease releases");
    try {
      await withWorkspaceMove(async () => {
        moveRan = true;
      });
    } catch (error) {
      if (error?.status === 409 && error?.message === "workspaceMoveBusy") {
        await new Promise((resolve) => setImmediate(resolve));
        continue;
      }
      throw error;
    }
  }

  const result = await waitWithTimeout(sseDone, 5_000, "graceful SSE EOF during handoff");
  assert.equal(result.ended, true);
  assert.equal(result.complete, true);
  await waitWithTimeout(upstreamClosed, 5_000, "upstream SSE closure during handoff");
});

test("#2648: cross-process workspace move closes an active SSE stream gracefully", async (t) => {
  let markUpstreamClosed;
  const upstreamClosed = new Promise((resolve) => {
    markUpstreamClosed = resolve;
  });
  const { bridgePort, envPatch } = await setupFixture(t, (req, res) => {
    if (req.url === "/v1/jobs/job-xproc/events") {
      res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store" });
      res.write("event: progress\ndata: {\"stage\":\"running\"}\n\n");
      res.on("close", () => markUpstreamClosed());
      return;
    }
    res.writeHead(404, { "content-type": "application/json" }).end("{}");
  });

  let onFirstEvent;
  const receivedFirstEvent = new Promise((resolve) => {
    onFirstEvent = resolve;
  });
  const sseDone = openSse(bridgePort, "/v1/jobs/job-xproc/events", (buffer) => {
    if (buffer.includes("event: progress")) onFirstEvent();
  });
  await waitWithTimeout(receivedFirstEvent, 5_000, "first SSE event before cross-process move");

  const childScript = `
    import { withWorkspaceMove } from ${JSON.stringify(workspaceActivityModuleUrl)};
    await withWorkspaceMove(async () => {
      process.stdin.resume();
      process.stdout.write("LOCKED\\n");
      await new Promise((resolve) => process.stdin.once("end", resolve));
    });
  `;
  const patchKeys = new Set(Object.keys(envPatch).map((key) => key.toLowerCase()));
  const childEnv = Object.fromEntries(
    Object.entries(process.env).filter(([key]) => !patchKeys.has(key.toLowerCase()))
  );
  const child = spawn(process.execPath, ["--input-type=module", "-e", childScript], {
    env: { ...childEnv, ...envPatch },
    stdio: ["pipe", "pipe", "pipe"],
    windowsHide: true,
  });
  let stderr = "";
  child.stderr.setEncoding("utf8");
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
  });
  t.after(async () => {
    child.stdin.destroy();
    child.stdout.destroy();
    child.stderr.destroy();
    if (child.exitCode === null) {
      child.kill();
      await waitWithTimeout(once(child, "exit"), 2_000, "cross-process mover teardown").catch(() => {});
    }
  });

  const childLocked = new Promise((resolve, reject) => {
    let stdout = "";
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
      if (stdout.includes("LOCKED")) resolve();
    });
    child.once("exit", (code) => {
      if (!stdout.includes("LOCKED")) {
        reject(new Error(`Cross-process mover exited (${code}) before acquiring lock: ${stderr}`));
      }
    });
  });

  await waitWithTimeout(childLocked, 5_000, "cross-process move lock acquisition");

  const result = await waitWithTimeout(sseDone, 5_000, "graceful SSE EOF from cross-process move");
  assert.equal(result.ended, true);
  assert.equal(result.complete, true);
  assert.match(result.buffer, /event: progress/);
  await waitWithTimeout(upstreamClosed, 5_000, "upstream SSE closure from cross-process move");

  child.stdin.end();
  const [exitCode] = await waitWithTimeout(once(child, "exit"), 5_000, "cross-process mover exit");
  assert.equal(exitCode, 0, stderr);
});

test("#2648: SSE stream completes cleanly when upstream sends, ends, and closes during slow lease release", async (t) => {
  const realRm = fsPromises.rm;
  let delayedUseMarkerRemovals = 0;
  const mockRm = t.mock.method(fsPromises, "rm", async (target, options) => {
    if (typeof target === "string" && path.basename(target).startsWith("use-")) {
      delayedUseMarkerRemovals += 1;
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    return realRm(target, options);
  });
  syncBuiltinESMExports();
  t.after(() => {
    mockRm.mock.restore();
    syncBuiltinESMExports();
  });

  const payload = 'event: status\ndata: {"status":"succeeded"}\n\n';
  const { bridgePort } = await setupFixture(t, (req, res) => {
    if (req.url === "/v1/jobs/job-fast-eof/events") {
      res.writeHead(200, {
        "content-type": "text/event-stream",
        "cache-control": "no-store",
        connection: "close",
      });
      res.end(payload);
      return;
    }
    res.writeHead(404, { "content-type": "application/json" }).end("{}");
  });

  const result = await waitWithTimeout(
    openSse(bridgePort, "/v1/jobs/job-fast-eof/events"),
    5_000,
    "SSE EOF after delayed lease release"
  );
  assert.ok(delayedUseMarkerRemovals >= 1, "must exercise delayed use-marker removal");
  assert.equal(result.ended, true);
  assert.equal(result.complete, true);
  assert.equal(result.buffer, payload);
});

test("#2648: sendOpenedEventStream settles cleanly when upstream is destroyed+complete or closes with complete=true", async (t) => {
  const server = createServer((_req, res) => {
    const upstream = new PassThrough();
    upstream.complete = true;
    upstream.destroy();
    assert.equal(upstream.destroyed, true);
    assert.equal(upstream.readableEnded, false);
    const controller = new AbortController();
    void sendOpenedEventStream(
      {
        upstream,
        status: 200,
        contentType: "text/event-stream",
        signal: controller.signal,
        clientSignal: controller.signal,
      },
      res,
      new AbortController().signal,
    );
  }).listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => {
    server.closeAllConnections();
    return new Promise((resolve) => server.close(resolve));
  });

  const alreadyDestroyed = await waitWithTimeout(
    openSse(server.address().port, "/v1/jobs/already-destroyed/events"),
    5_000,
    "sendOpenedEventStream on destroyed+complete upstream"
  );
  assert.equal(alreadyDestroyed.ended, true);
  assert.equal(alreadyDestroyed.complete, true);

  const closeServer = createServer((_req, res) => {
    const upstream = new PassThrough();
    upstream.complete = true;
    const controller = new AbortController();
    const done = sendOpenedEventStream(
      {
        upstream,
        status: 200,
        contentType: "text/event-stream",
        signal: controller.signal,
        clientSignal: controller.signal,
      },
      res,
      new AbortController().signal,
    );
    setImmediate(() => upstream.destroy());
    void done;
  }).listen(0, "127.0.0.1");
  await once(closeServer, "listening");
  t.after(() => {
    closeServer.closeAllConnections();
    return new Promise((resolve) => closeServer.close(resolve));
  });

  const closedComplete = await waitWithTimeout(
    openSse(closeServer.address().port, "/v1/jobs/closed-complete/events"),
    5_000,
    "sendOpenedEventStream on close with complete=true"
  );
  assert.equal(closedComplete.ended, true);
  assert.equal(closedComplete.complete, true);
});
