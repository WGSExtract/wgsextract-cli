import { Buffer } from "node:buffer";
import { once } from "node:events";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { createServer as createHttpServer, request as httpRequest } from "node:http";
import { isIP } from "node:net";
import path from "node:path";
import { parseArgs } from "node:util";
import { fileURLToPath } from "node:url";
import { build, createServer } from "vite";
import { createMockServer } from "../dev-mock/mock-server/server.mjs";
import { guidedAncestryBody } from "./mock-ancestry.mjs";
import { formatToolResponse } from "./preview-tools.mjs";
import { connectRealApi } from "./real-api.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const { values } = parseArgs({
  options: {
    host: { type: "string", default: "127.0.0.1" },
    port: { type: "string", default: "5173" },
    open: { type: "boolean" },
    "allowed-host": { type: "string", multiple: true },
    "mock-speed": { type: "string", default: "60" },
    "mock-tool-jobs": { type: "boolean" },
    "mock-guided": { type: "boolean" },
    api: { type: "string", default: "mock" },
    "server-json": { type: "string" },
    "review-password-file": { type: "string" },
    "library-edits": { type: "boolean" },
    "cache-dir": { type: "string" },
    "bundle-dir": { type: "string" },
    "build-test-bundle": { type: "boolean" },
    "warm-cache": { type: "boolean" },
    "warm-app": { type: "boolean" },
  },
});
const cacheDir = values["cache-dir"] ? path.resolve(root, values["cache-dir"]) : undefined;
const bundleDir = values["bundle-dir"] ? path.resolve(root, values["bundle-dir"]) : undefined;
const port = Number(values.port);
const speed = Number(values["mock-speed"]);
if (!Number.isInteger(port) || port < 0 || port > 65535) throw new Error("Invalid --port");
if (!Number.isFinite(speed) || speed < 0) throw new Error("Invalid --mock-speed");
const guideOps = new Set([
  "/v1/ops/microarray",
  "/v1/ops/extract/hirisplex-s",
  "/v1/ops/ancestry/admixture",
  "/v1/ops/lineage/y",
  "/v1/ops/lineage/mt",
  "/v1/ops/bam/to-cram",
  "/v1/ops/bam/to-bam",
  "/v1/ops/reads/sort",
  "/v1/ops/bam/unalign",
  "/v1/ops/bam/to-ubam",
  "/v1/ops/reads/subset",
]);
if (!["mock", "real"].includes(values.api)) throw new Error("--api must be mock or real");
if (values["warm-cache"] && values.api !== "mock") throw new Error("--warm-cache requires mock mode");
if (values["build-test-bundle"] && values.api !== "mock") throw new Error("--build-test-bundle requires mock mode");
if (values["build-test-bundle"] && !bundleDir) throw new Error("--build-test-bundle requires --bundle-dir");
for (const option of ["mock-guided", "mock-tool-jobs", "warm-app"]) {
  if (values[option] && (values.api !== "mock" || values.host !== "127.0.0.1")) {
    throw new Error(`--${option} requires a loopback mock preview`);
  }
}
const real = values.api === "real" ? await connectRealApi(values, root) : null;
const loopback = ["127.0.0.1", "::1"].includes(values.host);
if (!real && (values["server-json"] || values["review-password-file"])) {
  throw new Error("Discovery and review credentials require --api real");
}
if (values["library-edits"] && (!real || !loopback)) {
  throw new Error("--library-edits requires a loopback real preview");
}

let mock;
let resetMock;
let vite;
let staticServer;
let stopping = false;
function closeMock() {
  mock?.closeAllConnections();
  mock?.close();
}
function shutdown() {
  if (stopping) return;
  stopping = true;
  closeMock();
  if (staticServer) {
    staticServer.closeAllConnections?.();
    staticServer.close();
    process.exit(0);
  }
  if (!vite) process.exit(0);
  vite.httpServer?.closeAllConnections?.();
  // Don't let an in-flight Vite dep pre-bundle stall shutdown (#2011, #2133).
  setTimeout(() => process.exit(0), 250).unref();
  void vite
    .close()
    .catch(() => {})
    .finally(() => process.exit(0));
}
for (const signal of ["SIGINT", "SIGTERM"]) process.once(signal, shutdown);
// A test that started this preview over IPC owns it: exit when that runner goes away, even if it was killed (#2011).
if (process.channel) {
  process.channel.unref();
  if (!process.connected) shutdown();
  else process.once("disconnect", shutdown);
  process.on("message", (message) => {
    if (message && typeof message === "object" && message.type === "reset") {
      resetMock?.();
      if (process.connected && typeof process.send === "function") {
        process.send({ type: "reset-done", id: message.id });
      }
    }
  });
}

if (values["build-test-bundle"]) {
  if (existsSync(bundleDir)) {
    const info = statSync(bundleDir);
    if (!info.isDirectory() || readdirSync(bundleDir).length > 0) {
      throw new Error(`--bundle-dir must be nonexistent or empty: ${bundleDir}`);
    }
  }
  await build({
    root,
    logLevel: "error",
    define: {
      "import.meta.env.DEV": "true",
      __WGSE_LIBRARY_EDITS__: "Boolean(globalThis.__WGSE_PREVIEW_FLAGS__?.libraryEdits)",
      __WGSE_REAL_PREVIEW__: "Boolean(globalThis.__WGSE_PREVIEW_FLAGS__?.realPreview)",
      __WGSE_MOCK_GUIDED__: "Boolean(globalThis.__WGSE_PREVIEW_FLAGS__?.mockGuided)",
    },
    build: {
      outDir: bundleDir,
      emptyOutDir: false,
      minify: false,
      sourcemap: false,
    },
  });
  if (!stopping) process.exit(0);
}

if (values["warm-cache"]) {
  const targetCacheDir = cacheDir ?? path.join(root, "node_modules", ".vite");
  const metadataPath = path.join(targetCacheDir, "deps", "_metadata.json");
  try {
    vite = await createServer({
      root,
      cacheDir: targetCacheDir,
      optimizeDeps: { holdUntilCrawlEnd: false },
      plugins: [{ name: "next-preview-api" }],
      server: { middlewareMode: true, ws: false, watch: null },
    });
    const optimizer = vite.environments.client.depsOptimizer;
    if (optimizer) {
      await optimizer.init();
      await optimizer.scanProcessing;
      const deadline = Date.now() + 60_000;
      while (!stopping && !existsSync(metadataPath)) {
        if (Date.now() >= deadline) {
          throw new Error(`Timed out waiting for Vite dependency cache at ${metadataPath}`);
        }
        await new Promise((resolve) => setTimeout(resolve, 25));
      }
    }
  } finally {
    await vite?.close().catch(() => {});
  }
  if (!stopping) process.exit(0);
}

async function listenMock(avoidPort) {
  const options = {
    speed,
    formatResponse: formatToolResponse,
    prepareOperation: values["mock-guided"] ? guidedAncestryBody : undefined,
  };
  let candidate = createMockServer(options);
  candidate.server.listen(0, "127.0.0.1");
  await once(candidate.server, "listening");
  if (avoidPort > 0 && candidate.server.address().port === avoidPort) {
    // Keep the colliding socket open while binding a replacement so the OS assigns a distinct port (#2344).
    const replacement = createMockServer(options);
    try {
      replacement.server.listen(0, "127.0.0.1");
      await once(replacement.server, "listening");
    } finally {
      candidate.server.closeAllConnections();
      await new Promise((resolve) => candidate.server.close(() => resolve()));
    }
    candidate = replacement;
  }
  return candidate;
}

const MIME_TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".ico": "image/x-icon",
  ".woff2": "font/woff2",
  ".woff": "font/woff",
  ".txt": "text/plain; charset=utf-8",
  ".map": "application/json; charset=utf-8",
};

function loadStaticBundle(dir, flags) {
  const files = new Map();
  const walk = (current, prefix) => {
    for (const entry of readdirSync(current, { withFileTypes: true })) {
      if (entry.name.startsWith(".")) continue;
      const fullPath = path.join(current, entry.name);
      const urlPath = `${prefix}/${entry.name}`;
      if (entry.isDirectory()) {
        walk(fullPath, urlPath);
      } else {
        const ext = path.extname(entry.name);
        let body = readFileSync(fullPath);
        if (urlPath === "/next/index.html") {
          const script = `<script>globalThis.__WGSE_PREVIEW_FLAGS__=${JSON.stringify(flags)};</script>`;
          const html = body.toString("utf8");
          body = Buffer.from(
            html.includes("<head>") ? html.replace("<head>", `<head>${script}`) : `${script}${html}`,
            "utf8"
          );
        }
        files.set(urlPath, {
          body,
          contentType: MIME_TYPES[ext] ?? "application/octet-stream",
          immutable: urlPath.startsWith("/next/assets/"),
        });
      }
    }
  };
  walk(dir, "/next");
  return files;
}

function createPreviewApiMiddleware(getActivePort, isStaticFile = () => false) {
  return (request, response, next) => {
    if (real && !real.authorize(request, response)) return;
    const pathname = (request.url ?? "").split("?", 1)[0];
    if (
      (request.method === "GET" || request.method === "HEAD") &&
      !isStaticFile(pathname) &&
      (pathname === "/sign-in" ||
        pathname === "/next" ||
        (pathname.startsWith("/next/") && !/^\/next\/(?:@|src\/|node_modules\/|assets\/|index\.html$)/.test(pathname)))
    ) {
      request.url = "/next/index.html";
      return next();
    }
    if (!request.url?.startsWith("/v1/")) return next();
    const route = request.url.split("?")[0];
    const ops = /^\/v1\/ops(?:\/[a-z0-9-]+(?:\/[a-z0-9-]+)*)?$/;
    const testJob = values["mock-tool-jobs"] && request.method === "POST" && route !== "/v1/ops" && ops.test(route);
    const knownRead =
      request.method === "GET" &&
      (!real || loopback || !route.endsWith("/log")) &&
      (request.url === "/v1/library" ||
        /^\/v1\/(?:disks|jobs(?:\/[A-Za-z0-9-]+(?:\/(?:events|log))?)?)$/.test(route) ||
        (!real && (ops.test(route) || route === "/v1/system")));
    const mockEstimate = !real && request.method === "POST" && route === "/v1/estimate";
    const guidedOperation = guideOps.has(route);
    const activePort = getActivePort();
    const guided =
      values["mock-guided"] &&
      request.headers.host === `127.0.0.1:${activePort}` &&
      ((request.method === "GET" && guidedOperation) ||
        (request.method === "POST" &&
          guidedOperation &&
          request.headers.origin === `http://127.0.0.1:${activePort}` &&
          request.headers["content-type"] === "application/json"));
    const mutation =
      /^\/v1\/library\/(?:register|scan|import|suggest|people(?:\/[a-f0-9]{32}(?:[a-f0-9]{32})?(?:\/(?:remove|primary))?)?|files\/(?:[a-f0-9]{64}\/(?:visibility|origin|person)|visibility|origin))$/.test(
        request.url
      );
    const removableOutputs = /^\/v1\/library\/people\/[a-f0-9]{32}(?:[a-f0-9]{32})?\/removable-outputs$/.test(
      request.url
    );
    const deepScan = /^\/v1\/library\/scan\/[a-f0-9]{32}$/.test(request.url);
    const libraryWrite =
      ((request.method === "POST" && mutation && request.headers["content-type"] === "application/json") ||
        (request.method === "DELETE" && (route === "/v1/library/suggest" || deepScan))) &&
      request.headers.origin === `http://${request.headers.host}`;
    const editing =
      values["library-edits"] &&
      ((request.method === "GET" &&
        (route === "/v1/browse" || request.url === "/v1/library?include_unlisted=1" || removableOutputs || deepScan)) ||
        libraryWrite);
    if (
      (knownRead || editing || guided || mockEstimate || testJob) &&
      !request.headers.authorization &&
      !request.headers.cookie &&
      !request.headers["x-gfc-token"]
    )
      return next();
    response.writeHead(404);
    response.end();
  };
}

const configuredAllowedHosts = (values["allowed-host"] ?? [])
  .map((entry) => entry.trim().toLowerCase())
  .filter(Boolean);

function parseHostHeader(hostHeader) {
  if (typeof hostHeader !== "string" || hostHeader.length === 0) return null;
  if (hostHeader.startsWith("[")) {
    const match = /^\[([^\]]+)\](?::(\d{1,5}))?$/.exec(hostHeader);
    if (!match) return null;
    if (match[2] !== undefined && Number(match[2]) > 65535) return null;
    return isIP(match[1]) === 6 ? match[1].toLowerCase() : null;
  }
  const match = /^([^:\s/]+)(?::(\d{1,5}))?$/.exec(hostHeader);
  if (!match) return null;
  if (match[2] !== undefined && Number(match[2]) > 65535) return null;
  return match[1].toLowerCase();
}

function isAllowedHost(hostHeader) {
  const host = parseHostHeader(hostHeader);
  if (!host) return false;
  if (isIP(host) !== 0 || host === "localhost" || host.endsWith(".localhost")) return true;
  return configuredAllowedHosts.some((allowed) =>
    allowed.startsWith(".") ? host === allowed.slice(1) || host.endsWith(allowed) : host === allowed
  );
}

let target = real?.target;
if (!target) {
  const started = await listenMock(port);
  mock = started.server;
  resetMock = started.reset;
  target = `http://127.0.0.1:${mock.address().port}`;
}
let boundPort = port;
try {
  if (bundleDir) {
    const targetUrl = new URL(target);
    const staticFiles = loadStaticBundle(bundleDir, {
      libraryEdits: values["library-edits"] === true,
      realPreview: real !== null,
      mockGuided: values["mock-guided"] === true,
    });
    const middleware = createPreviewApiMiddleware(
      () => {
        const address = staticServer?.address();
        return typeof address === "object" && address ? address.port : boundPort;
      },
      (pathname) => staticFiles.has(pathname)
    );
    staticServer = createHttpServer((request, response) => {
      if (!isAllowedHost(request.headers.host)) {
        response.writeHead(403, { "Cache-Control": "no-store" }).end();
        return;
      }
      middleware(request, response, () => {
        if (request.url?.startsWith("/v1/")) {
          request.socket?.setNoDelay?.(true);
          const proxyHeaders = real ? real.proxyHeaders(request.headers) : { ...request.headers };
          proxyHeaders.host = targetUrl.host;
          const upstream = httpRequest(
            {
              hostname: targetUrl.hostname,
              port: targetUrl.port,
              path: request.url,
              method: request.method,
              headers: proxyHeaders,
            },
            (upstreamResponse) => {
              response.writeHead(upstreamResponse.statusCode ?? 502, upstreamResponse.headers);
              response.flushHeaders?.();
              const abortDownstream = () => {
                if (!response.writableEnded) response.destroy();
              };
              upstreamResponse.once("aborted", abortDownstream);
              upstreamResponse.once("error", abortDownstream);
              upstreamResponse.once("close", () => {
                if (!upstreamResponse.complete) abortDownstream();
              });
              upstreamResponse.pipe(response);
            }
          );
          upstream.on("error", () => {
            if (!response.headersSent) {
              response.writeHead(502);
              response.end();
            } else if (!response.writableEnded) {
              response.destroy();
            }
          });
          response.on("close", () => {
            if (!response.writableEnded) upstream.destroy();
          });
          request.on("aborted", () => {
            upstream.destroy();
          });
          request.pipe(upstream);
          return;
        }
        const pathname = (request.url ?? "").split("?", 1)[0];
        const asset = staticFiles.get(pathname);
        if (!asset || (request.method !== "GET" && request.method !== "HEAD")) {
          response.writeHead(404);
          response.end();
          return;
        }
        response.writeHead(200, {
          "Content-Type": asset.contentType,
          "Content-Length": asset.body.length,
          "Cache-Control": asset.immutable ? "public, max-age=3600" : "no-store",
        });
        response.end(request.method === "HEAD" ? undefined : asset.body);
      });
    });
    await new Promise((resolve, reject) => {
      const onError = (error) => {
        staticServer.off("listening", onListening);
        if (error?.code === "EADDRINUSE") reject(new Error(`Port ${port} is already in use`));
        else reject(error);
      };
      const onListening = () => {
        staticServer.off("error", onError);
        resolve();
      };
      staticServer.once("error", onError);
      staticServer.once("listening", onListening);
      staticServer.listen(port, values.host);
    });
    const address = staticServer.address();
    if (address && typeof address === "object") boundPort = address.port;
    if (!stopping && process.connected && typeof process.send === "function") {
      process.send({ type: "ready", port: boundPort });
    }
  } else {
    vite = await createServer({
      root,
      ...(cacheDir ? { cacheDir } : {}),
      define: {
        __WGSE_LIBRARY_EDITS__: JSON.stringify(values["library-edits"] === true),
        __WGSE_REAL_PREVIEW__: JSON.stringify(real !== null),
        __WGSE_MOCK_GUIDED__: JSON.stringify(values["mock-guided"] === true),
      },
      plugins: [
        {
          name: "next-preview-api",
          configureServer(server) {
            server.middlewares.use(
              createPreviewApiMiddleware(() => {
                const serverAddress = server.httpServer?.address();
                return typeof serverAddress === "object" && serverAddress ? serverAddress.port : boundPort;
              })
            );
          },
        },
      ],
      server: {
        host: values.host,
        port,
        strictPort: true,
        allowedHosts: values["allowed-host"],
        ...(real ? { cors: false, ws: false, watch: null } : {}),
        fs: { allow: [root] },
        open: values.open ? "/next/" : false,
        proxy: {
          "/v1/": { target, changeOrigin: true, configure: real?.configure },
        },
      },
    });
    await vite.listen();
    if (values["warm-app"]) {
      // Finish the cold app crawl before the test starts its navigation deadline.
      const client = vite.environments.client;
      await client.transformRequest("/src/main.ts");
      await client.waitForRequestsIdle();
    }
    const address = vite.httpServer?.address();
    if (address && typeof address === "object") boundPort = address.port;
    if (!stopping) {
      vite.printUrls();
      if (process.connected && typeof process.send === "function") {
        process.send({ type: "ready", port: boundPort });
      }
    }
  }
} catch (error) {
  closeMock();
  staticServer?.closeAllConnections?.();
  staticServer?.close();
  await vite?.close().catch(() => {});
  if (!stopping) throw error;
}
