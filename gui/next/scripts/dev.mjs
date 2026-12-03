import { once } from "node:events";
import { parseArgs } from "node:util";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { createMockServer } from "../dev-mock/mock-server/server.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const { values } = parseArgs({
  options: {
    host: { type: "string", default: "127.0.0.1" },
    port: { type: "string", default: "5173" },
    open: { type: "boolean" },
    "allowed-host": { type: "string", multiple: true },
    "mock-speed": { type: "string", default: "60" },
    "mock-guided": { type: "boolean" },
    api: { type: "string", default: "mock" },
  },
});
const port = Number(values.port);
const speed = Number(values["mock-speed"]);
if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Invalid --port");
if (!Number.isFinite(speed) || speed < 0) throw new Error("Invalid --mock-speed");
if (values["mock-guided"] && (values.api !== "mock" || values.host !== "127.0.0.1")) {
  throw new Error("--mock-guided requires a loopback mock preview");
}
if (values.api !== "mock") throw new Error("This preview launcher only supports --api mock");

// Each dev session has its own synthetic data. Never forward credentials.
const guideOps = new Set([
  "/v1/ops/bam/to-cram", "/v1/ops/bam/to-bam", "/v1/ops/bam/sort",
  "/v1/ops/bam/unalign", "/v1/ops/bam/to-ubam", "/v1/ops/extract/bam-subset",
]);
const { server: mock } = createMockServer({ speed });
mock.listen(0, "127.0.0.1");
await once(mock, "listening");
const target = `http://127.0.0.1:${mock.address().port}`;
let vite;
try {
  vite = await createServer({
    root,
    plugins: [{
      name: "next-preview-reads",
      configureServer(server) {
        server.middlewares.use((request, response, next) => {
          if (!request.url?.startsWith("/v1/")) return next();
          const route = request.url.split("?")[0];
          const noCredentials = !request.headers.authorization && !request.headers.cookie && !request.headers["x-gfc-token"];
          const basicRead = request.method === "GET" && /^\/v1\/(?:library|disks|jobs\/[A-Za-z0-9-]+\/events)$/.test(route);
          const guide = values["mock-guided"] && request.headers.host === `127.0.0.1:${port}` && (
            (request.method === "GET" && (guideOps.has(route) || /^\/v1\/jobs\/[A-Za-z0-9-]+$/.test(route)))
            || (request.method === "POST" && guideOps.has(route)
              && request.headers.origin === `http://127.0.0.1:${port}` && request.headers["content-type"] === "application/json")
          );
          if (noCredentials && (basicRead || guide)) return next();
          response.writeHead(404);
          response.end();
        });
      },
    }],
    server: {
      host: values.host,
      port,
      strictPort: true,
      allowedHosts: values["allowed-host"],
      fs: { allow: [root] },
      open: values.open ? "/next/" : false,
      proxy: {
        "/v1/": { target, changeOrigin: true },
      },
    },
  });
  await vite.listen();
  vite.printUrls();
} catch (error) {
  mock.closeAllConnections();
  mock.close();
  await vite?.close();
  throw error;
}

let stopping = false;
function shutdown() {
  if (stopping) return;
  stopping = true;
  mock.closeAllConnections();
  mock.close();
  void vite.close();
}
for (const signal of ["SIGINT", "SIGTERM"]) process.once(signal, shutdown);
// A test that started this preview over IPC owns it: exit when that runner goes away, even if it was killed (#2011).
if (process.channel) {
  process.channel.unref();
  process.once("disconnect", shutdown);
}
