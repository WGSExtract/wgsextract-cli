import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { dataEnvironment } from "./workspace-fixture.mjs";

const { createRequestHandler } = await import("../dist/web/src/server/routes.js");
const { appSettingsPath } = await import("../dist/web/src/server/workspace-location.js");
const { withWorkspaceMove } = await import("../dist/web/src/server/workspace-activity.js");
const { systemNetworkCost } = await import("../dist/web/src/server/network-cost/detector.js");

const apiToken = "sse-workspace-move-test-token-0123456789abc";
const cliToken = "cli-sse-workspace-move-token";

test("#2648: open /v1/jobs/:id/events SSE stream does not block withWorkspaceMove and closes cleanly on workspace move", async (t) => {
  t.mock.method(systemNetworkCost, "detect", async () => "unconstrained");
  const root = await mkdtemp(path.join(tmpdir(), "wgse-sse-move-"));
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

  let upstreamClosed = false;
  let upstreamResponse;
  const cli = createServer((req, res) => {
    if (req.headers.authorization !== `Bearer ${cliToken}`) {
      res.writeHead(401).end();
      return;
    }
    if (req.url === "/v1/jobs/job-live/events") {
      upstreamResponse = res;
      res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store" });
      res.write("event: progress\ndata: {\"stage\":\"running\"}\n\n");
      res.on("close", () => {
        upstreamClosed = true;
      });
      return;
    }
    res.writeHead(404, { "content-type": "application/json" }).end("{}");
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

  const bridgePort = bridge.address().port;
  const sseEnd = new Promise((resolve, reject) => {
    const req = httpRequest({
      hostname: "127.0.0.1",
      port: bridgePort,
      path: "/v1/jobs/job-live/events",
      method: "GET",
      headers: { "x-gfc-token": apiToken },
    }, (res) => {
      assert.equal(res.statusCode, 200);
      let buffer = "";
      res.setEncoding("utf8");
      res.on("data", (chunk) => {
        buffer += chunk;
        if (buffer.includes("event: progress")) {
          onFirstEvent();
        }
      });
      res.on("end", () => resolve(buffer));
      res.on("close", () => resolve(buffer));
    });
    req.on("error", reject);
    req.end();
  });

  let onFirstEvent;
  const receivedFirstEvent = new Promise((resolve) => {
    onFirstEvent = resolve;
  });
  await receivedFirstEvent;

  // An active SSE stream must NOT hold withWorkspaceUse, so withWorkspaceMove succeeds
  // instead of rejecting with 409 workspaceMoveBusy.
  let moveRan = false;
  await withWorkspaceMove(async () => {
    moveRan = true;
  });
  assert.equal(moveRan, true);

  // Starting the workspace move must also close the active SSE stream cleanly.
  const payload = await sseEnd;
  assert.match(payload, /event: progress/);
  await new Promise((resolve) => setTimeout(resolve, 25));
  assert.equal(upstreamClosed || upstreamResponse?.destroyed, true);
});
