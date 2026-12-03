import { once } from "node:events";
import { parseArgs } from "node:util";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { createMockServer } from "../dev-mock/mock-server/server.mjs";
import { formatToolResponse } from "./preview-tools.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const { values } = parseArgs({
  options: {
    host: { type: "string", default: "127.0.0.1" },
    port: { type: "string", default: "5173" },
    open: { type: "boolean" },
    "allowed-host": { type: "string", multiple: true },
    "mock-speed": { type: "string", default: "60" },
    "mock-tool-jobs": { type: "boolean" },
  },
});
const port = Number(values.port);
const speed = Number(values["mock-speed"]);
if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Invalid --port");
if (!Number.isFinite(speed) || speed < 0) throw new Error("Invalid --mock-speed");
if (values["mock-tool-jobs"] && values.host !== "127.0.0.1") {
  throw new Error("--mock-tool-jobs requires the loopback preview");
}

// Each dev session has its own synthetic data. Never forward credentials.
const { server: mock } = createMockServer({ speed, formatResponse: formatToolResponse });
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
          const ops = /^\/v1\/ops(?:\/[a-z0-9-]+(?:\/[a-z0-9-]+)*)?$/;
          const read = (request.method === "GET" &&
            (ops.test(route) || /^\/v1\/(?:library|disks|system|jobs\/[A-Za-z0-9-]+(?:\/events)?)$/.test(route)))
            || (request.method === "POST" && route === "/v1/estimate");
          const testJob = values["mock-tool-jobs"] && request.method === "POST" && route !== "/v1/ops" && ops.test(route);
          if ((read || testJob) && !request.headers.authorization && !request.headers.cookie &&
              !request.headers["x-gfc-token"]) return next();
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
