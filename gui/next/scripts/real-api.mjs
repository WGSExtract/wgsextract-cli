import { Buffer } from "node:buffer";
import { timingSafeEqual } from "node:crypto";
import { open, realpath } from "node:fs/promises";
import { isAbsolute, relative, resolve, sep } from "node:path";

async function privateText(path, root) {
  const resolved = await realpath(path);
  const fromRoot = relative(await realpath(root), resolved);
  if (!isAbsolute(fromRoot) && fromRoot !== ".." && !fromRoot.startsWith(`..${sep}`)) {
    throw new Error("Real API credentials must be outside the Vite root");
  }
  const file = await open(resolved, "r");
  try {
    const info = await file.stat();
    if (
      !info.isFile() ||
      info.size > 4096 ||
      (process.getuid && (info.uid !== process.getuid() || (info.mode & 0o077) !== 0))
    ) {
      throw new Error("Real API credentials must be small, private regular files");
    }
    return await file.readFile("utf8");
  } finally {
    await file.close();
  }
}

export async function connectRealApi(values, root) {
  if (!values["server-json"]) throw new Error("--api real requires --server-json");
  const loopback = values.host === "127.0.0.1" || values.host === "::1";
  if (!loopback && !values["review-password-file"]) {
    throw new Error("Non-loopback real preview requires --review-password-file");
  }
  const discovery = JSON.parse(await privateText(resolve(values["server-json"]), root));
  const { url, token, pid } = discovery;
  if (
    typeof url !== "string" ||
    !/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}\/v1$/.test(url) ||
    typeof token !== "string" ||
    !/^[A-Za-z0-9_-]+$/.test(token) ||
    !Number.isInteger(pid) ||
    pid <= 1 ||
    pid > 0x7fffffff
  ) {
    throw new Error("Expected discovery for a numeric IPv4 loopback server");
  }
  const authorization = `Bearer ${token}`;
  try {
    process.kill(pid, 0);
    const response = await fetch(`${url}/`, {
      headers: { authorization },
      redirect: "error",
      signal: globalThis.AbortSignal.timeout(3000),
    });
    const index = response.ok ? await response.json() : null;
    if (index?.name !== "wgsextract" || typeof index.version !== "string") throw new Error();
  } catch {
    throw new Error("Could not verify the running WGS Extract server from discovery");
  }

  let reviewAuth;
  if (values["review-password-file"]) {
    const password = (await privateText(resolve(values["review-password-file"]), root)).trim();
    if (!/^[a-f0-9]{64}$/.test(password)) throw new Error("Use 32 random bytes in lowercase hex for review");
    reviewAuth = Buffer.from(`Basic ${Buffer.from(`review:${password}`).toString("base64")}`);
  }

  return {
    target: new URL(url).origin,
    authorize(request, response) {
      const { origin, authorization: presented = "" } = request.headers;
      if (
        request.headers["sec-fetch-site"] === "cross-site" ||
        (origin !== undefined && origin !== `http://${request.headers.host}`)
      ) {
        response.writeHead(403, { "Cache-Control": "no-store" }).end();
        return false;
      }
      if (reviewAuth) {
        const candidate = Buffer.from(presented);
        if (candidate.length !== reviewAuth.length || !timingSafeEqual(candidate, reviewAuth)) {
          response
            .writeHead(401, {
              "WWW-Authenticate": 'Basic realm="WGS Extract review"',
              "Cache-Control": "no-store",
            })
            .end();
          return false;
        }
      }
      delete request.headers.authorization;
      return true;
    },
    configure(proxy) {
      proxy.on("proxyReq", (request) => {
        request.removeHeader("origin");
        request.removeHeader("x-wgse-job-invocation");
        request.removeHeader("x-wgse-job-inputs");
        request.setHeader("Authorization", authorization);
      });
    },
    proxyHeaders(headers) {
      const next = { ...headers };
      delete next.origin;
      delete next["x-wgse-job-invocation"];
      delete next["x-wgse-job-inputs"];
      next.authorization = authorization;
      return next;
    },
  };
}
