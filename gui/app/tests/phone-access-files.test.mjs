import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { cp, mkdir, mkdtemp, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { dataEnvironment } from "./workspace-fixture.mjs";

const { createRequestHandler } = await import("../dist/web/src/server/routes.js");
const { PhoneAccessStore, phoneCookieHeader, phoneTokenHeader } = await import("../dist/web/src/server/phone-access.js");
const { appSettingsPath } = await import("../dist/web/src/server/workspace-location.js");
const { systemNetworkCost } = await import("../dist/web/src/server/network-cost/detector.js");

const desktopToken = "desktop-secret-0123456789abcdefghijklmnop";

function phoneManifest() {
  return {
    id: "wgs-extract",
    displayName: "WGS Extract",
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
                configFile: { path: "{{usersWorkspace}}/config.toml" },
                settings: [{ id: "keep_awake", key: "keep_awake", label: "Keep awake", value: false }],
              },
            ],
          },
        ],
      },
    ],
  };
}

function sendRaw(baseURL, target, options = {}) {
  return new Promise((resolve, reject) => {
    const req = httpRequest(baseURL, { path: target, method: options.method ?? "GET", headers: options.headers }, async (res) => {
      try {
        const chunks = [];
        for await (const chunk of res) chunks.push(chunk);
        resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks).toString("utf8") });
      } catch (error) {
        reject(error);
      }
    });
    req.on("error", reject);
    if (options.body !== undefined) req.write(options.body);
    req.end();
  });
}

async function createPhoneFixture(t) {
  t.mock.method(systemNetworkCost, "detect", async () => "unconstrained");
  const rootDir = await mkdtemp(path.join(tmpdir(), "wgsextract-phone-access-"));
  for (const [key, value] of Object.entries(dataEnvironment(rootDir))) {
    const prior = process.env[key];
    process.env[key] = value;
    t.after(() => {
      if (prior === undefined) delete process.env[key];
      else process.env[key] = prior;
    });
  }
  t.after(() => rm(rootDir, { force: true, recursive: true }));
  await mkdir(path.dirname(appSettingsPath()), { recursive: true });
  await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "deferred" }));
  await mkdir(path.join(rootDir, "next"), { recursive: true });
  await cp(new URL("../../next/index.html", import.meta.url), path.join(rootDir, "next", "index.html"));

  const allowedDir = path.join(await realpath(rootDir), "allowed");
  const reportFile = path.join(allowedDir, "QC-report.html");
  const imageFile = path.join(allowedDir, "coverage.png");
  const textFile = path.join(allowedDir, "summary.txt");
  const vcfFile = path.join(allowedDir, "sample.vcf.gz");
  const reportJsonFile = path.join(allowedDir, "report.json");
  const outsideFile = path.join(path.dirname(allowedDir), "secret.txt");
  const escapedLink = path.join(allowedDir, "escape.txt");
  await mkdir(allowedDir);
  await writeFile(reportFile, "<!doctype html><h1>Finished QC</h1><script>alert(1)</script>");
  await writeFile(imageFile, Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]));
  await writeFile(textFile, "mean_depth=32.4\n");
  await writeFile(vcfFile, "BGZF-VCF-PAYLOAD-0123456789");
  await writeFile(reportJsonFile, JSON.stringify({ summary: "ok" }));
  await writeFile(outsideFile, "outside-root-secret");
  if (process.platform !== "win32") await symlink(outsideFile, escapedLink);

  let allowedRoots = [allowedDir];
  const finishedOutputs = [
    { path: reportFile, kind: "report" },
    { path: imageFile, kind: "image" },
    { path: textFile, kind: "text" },
    { path: vcfFile, kind: "vcf" },
    { path: outsideFile },
    { path: escapedLink },
    { path: allowedDir },
  ];
  const libraryEntry = {
    id: createHash("sha256").update(vcfFile).digest("hex"),
    name: path.basename(vcfFile),
    location: vcfFile,
  };

  const upstream = createServer((req, res) => {
    const parsed = new URL(req.url, "http://127.0.0.1");
    if (parsed.pathname === "/v1") {
      return res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ allowed_paths: allowedRoots }));
    }
    if (parsed.pathname === "/v1/jobs") {
      return res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({
        jobs: [{ id: "qc-done", op: "report", status: "succeeded" }, { id: "qc-live", op: "report", status: "running" }],
      }));
    }
    if (parsed.pathname === "/v1/jobs/qc-done") {
      return res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({
        id: "qc-done",
        op: "report",
        status: "succeeded",
        result: { outputs: finishedOutputs },
      }));
    }
    if (parsed.pathname === "/v1/jobs/qc-live") {
      return res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({
        id: "qc-live",
        op: "report",
        status: "running",
        result: { outputs: [{ path: reportFile }] },
      }));
    }
    if (parsed.pathname === "/v1/jobs/qc-done/log") {
      return res.writeHead(200, { "content-type": "application/octet-stream" }).end("private-job-log /home/user/secret.cram\n");
    }
    if (parsed.pathname === "/v1/report") {
      return res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ ok: true, sections: [] }));
    }
    if (parsed.pathname === "/v1/jobs/qc-done/report") {
      return res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ ok: true }));
    }
    if (parsed.pathname === "/v1/library") {
      const includeUnlisted = parsed.searchParams.get("include_unlisted") === "1";
      const items = [includeUnlisted ? libraryEntry : { id: libraryEntry.id, name: libraryEntry.name }];
      return res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ people: [], unassigned: items }));
    }
    res.writeHead(404, { "content-type": "application/json" }).end("{}");
  });
  await new Promise((resolve) => upstream.listen(0, "127.0.0.1", resolve));
  t.after(() => {
    upstream.closeAllConnections();
    return new Promise((resolve) => upstream.close(resolve));
  });

  let clock = 1_770_000_000_000;
  const phoneAccess = new PhoneAccessStore({ now: () => clock });
  const address = { url: `http://127.0.0.1:${upstream.address().port}/v1`, token: "cli-internal-bearer", concurrentJobEvents: true };
  const context = {
    addDevReloadClient() {},
    apiToken: desktopToken,
    appVersion: "1.0.0",
    bundleRoot: rootDir,
    defaultLocale: "en",
    distRoot: rootDir,
    dynamicActions: new Map(),
    enableDevReload: false,
    hostnames: ["phone-host.test"],
    jobServer: { activeAddress: () => address, address: async () => address },
    localizedBundleLoader: { load: async () => ({ manifest: phoneManifest(), labels: {} }) },
    loadBundle: async () => ({}),
    manifest: phoneManifest(),
    maxBodyBytes: 1_048_576,
    moveWorkspace: async () => undefined,
    phoneAccess,
    repoRoot: rootDir,
    runProcess: async () => ({ exitCode: 0, stdout: "", stderr: "" }),
    sourceBundleRoot: rootDir,
    shutdown() {},
    webRoot: rootDir,
  };
  const appServer = createServer(createRequestHandler(context));
  appServer.listen(0, "127.0.0.1");
  await once(appServer, "listening");
  t.after(() => {
    appServer.closeAllConnections();
    return new Promise((resolve) => appServer.close(resolve));
  });
  const port = appServer.address().port;
  return {
    baseURL: `http://127.0.0.1:${port}`,
    remoteHost: `phone-host.test:${port}`,
    phoneAccess,
    libraryEntry,
    reportFile,
    advanceTime: (ms) => { clock += ms; },
    setAllowedRoots: (roots) => { allowedRoots = roots; },
  };
}

test("#2178: paired phone sessions view sandboxed reports/images/text and download VCFs with ranges", async (t) => {
  const fx = await createPhoneFixture(t);
  const { session, token } = fx.phoneAccess.pair({ label: "Alex's Phone", lifetimeMs: 60_000 });
  const phoneHeaders = { host: fx.remoteHost, [phoneTokenHeader]: token };
  const cookieHeader = phoneCookieHeader(token, 60).split(";")[0];

  // /next/ served to a paired phone must never leak the desktop API token.
  const page = await sendRaw(fx.baseURL, "/next/", { headers: { host: fx.remoteHost, cookie: cookieHeader } });
  assert.equal(page.status, 200);
  assert.doesNotMatch(page.body, new RegExp(desktopToken));
  assert.ok(page.body.includes('<meta name="wgse-phone-session" content="1">'));

  // Phone settings snapshot marks remote mode, exposes pairing permissions, and hides local paths.
  const settingsRes = await sendRaw(fx.baseURL, "/api/next/settings", {
    method: "POST",
    headers: { ...phoneHeaders, "content-type": "application/json" },
    body: "{}",
  });
  assert.equal(settingsRes.status, 200);
  const settings = JSON.parse(settingsRes.body);
  assert.equal(settings.remote, true);
  assert.equal(settings.workspace, "");
  assert.equal(settings.path, "");
  assert.deepEqual(settings.phoneSession.permissions, { viewResults: true, downloadResults: true });
  assert.equal(settings.phoneSession.label, "Alex's Phone");

  // Outputs list returns opaque receipts with viewable flags and no local folderReceipt.
  const outputsRes = await sendRaw(fx.baseURL, "/api/next/jobs/qc-done/outputs", { headers: phoneHeaders });
  assert.equal(outputsRes.status, 200);
  const outputs = JSON.parse(outputsRes.body);
  assert.equal(outputs.folderReceipt, undefined);
  assert.equal(outputs.source, undefined);
  assert.equal(outputs.files[0].viewable, true);  // QC-report.html
  assert.equal(outputs.files[1].viewable, true);  // coverage.png
  assert.equal(outputs.files[2].viewable, true);  // summary.txt
  assert.equal(outputs.files[3].viewable, false); // sample.vcf.gz

  const [htmlUrl, pngUrl, txtUrl, vcfUrl] = outputs.files.map(
    ({ receipt }) => `/api/next/files/jobs/qc-done/${receipt}`,
  );

  // Prepare + top-level View for HTML report with sandboxed CSP.
  const prepView = await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    method: "POST",
    headers: { ...phoneHeaders, "content-type": "application/json" },
  });
  assert.equal(prepView.status, 200);
  const viewCookie = prepView.headers["set-cookie"]?.[0] ?? "";
  assert.ok(viewCookie.includes(`Path=${htmlUrl}/view;`) && viewCookie.includes("HttpOnly") && viewCookie.includes("SameSite=Strict"));
  assert.ok(viewCookie.includes(`.${session.id}.`));

  const htmlRes = await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    headers: { host: fx.remoteHost, cookie: viewCookie.split(";")[0] },
  });
  assert.equal(htmlRes.status, 200);
  assert.match(htmlRes.headers["content-type"], /^text\/html\b/);
  assert.match(htmlRes.headers["content-security-policy"], /^sandbox; default-src 'none'; script-src 'none'/);
  assert.equal(htmlRes.headers["x-content-type-options"], "nosniff");
  assert.match(htmlRes.headers["content-disposition"], /^inline;/);
  assert.match(htmlRes.body, /Finished QC/);

  // Image and plain text view via HttpOnly wgse_phone session cookie directly.
  const pngRes = await sendRaw(fx.baseURL, `${pngUrl}/view`, { headers: { host: fx.remoteHost, cookie: cookieHeader } });
  assert.equal(pngRes.status, 200);
  assert.equal(pngRes.headers["content-type"], "image/png");
  const txtRes = await sendRaw(fx.baseURL, `${txtUrl}/view`, { headers: { host: fx.remoteHost, cookie: cookieHeader } });
  assert.equal(txtRes.status, 200);
  assert.match(txtRes.headers["content-type"], /^text\/plain\b/);
  assert.equal(txtRes.body, "mean_depth=32.4\n");

  // Compressed VCF cannot be viewed inline (415) and downloads with Range support.
  assert.equal((await sendRaw(fx.baseURL, `${vcfUrl}/view`, { headers: phoneHeaders })).status, 415);
  const prepDownload = await sendRaw(fx.baseURL, `${vcfUrl}/download`, {
    method: "POST",
    headers: { ...phoneHeaders, "content-type": "application/json" },
  });
  assert.equal(prepDownload.status, 200);
  const dlCookie = (prepDownload.headers["set-cookie"]?.[0] ?? "").split(";")[0];
  const ranged = await sendRaw(fx.baseURL, `${vcfUrl}/download`, {
    headers: { host: fx.remoteHost, cookie: dlCookie, range: "bytes=5-7" },
  });
  assert.equal(ranged.status, 206);
  assert.equal(ranged.headers["content-range"], "bytes 5-7/27");
  assert.match(ranged.headers["content-disposition"], /^attachment;.*sample\.vcf\.gz/);
  assert.equal(ranged.body, "VCF");
  assert.equal((await sendRaw(fx.baseURL, `${vcfUrl}/download`, { headers: { ...phoneHeaders, range: "bytes=-0" } })).status, 416);

  // Library listing hides paths and opaque library download supports Range.
  const libList = await sendRaw(fx.baseURL, "/api/next/library", { headers: phoneHeaders });
  assert.equal(libList.status, 200);
  assert.deepEqual(JSON.parse(libList.body), { people: [], unassigned: [{ id: fx.libraryEntry.id, name: "sample.vcf.gz" }] });
  const libDl = await sendRaw(fx.baseURL, `/api/next/files/library/${fx.libraryEntry.id}/download`, {
    headers: { ...phoneHeaders, range: "bytes=0-3" },
  });
  assert.equal(libDl.status, 206);
  assert.equal(libDl.body, "BGZF");
});

test("#2178: phone pairing permissions, expiry, revocation and unpaired requests are strictly enforced", async (t) => {
  const fx = await createPhoneFixture(t);
  const full = fx.phoneAccess.pair({ label: "Full Phone", lifetimeMs: 30_000 });
  const viewOnly = fx.phoneAccess.pair({ label: "View Phone", permissions: { viewResults: true, downloadResults: false }, lifetimeMs: 60_000 });
  const dlOnly = fx.phoneAccess.pair({ label: "Download Phone", permissions: { viewResults: false, downloadResults: true }, lifetimeMs: 60_000 });
  const otherPhone = fx.phoneAccess.pair({ label: "Second Phone", lifetimeMs: 60_000 });

  const outputs = JSON.parse((await sendRaw(fx.baseURL, "/api/next/jobs/qc-done/outputs", {
    headers: { host: fx.remoteHost, [phoneTokenHeader]: full.token },
  })).body);
  const htmlUrl = `/api/next/files/jobs/qc-done/${outputs.files[0].receipt}`;
  const vcfUrl = `/api/next/files/jobs/qc-done/${outputs.files[3].receipt}`;

  // View-only phone can view HTML, cannot download VCF or library file.
  const viewHeaders = { host: fx.remoteHost, [phoneTokenHeader]: viewOnly.token };
  assert.equal((await sendRaw(fx.baseURL, `${htmlUrl}/view`, { headers: viewHeaders })).status, 200);
  const viewOnlyDl = await sendRaw(fx.baseURL, `${vcfUrl}/download`, { headers: viewHeaders });
  assert.equal(viewOnlyDl.status, 403);
  assert.equal(JSON.parse(viewOnlyDl.body).code, "phone_permission_denied");
  const viewOnlyLibDl = await sendRaw(fx.baseURL, `/api/next/files/library/${fx.libraryEntry.id}/download`, { headers: viewHeaders });
  assert.equal(viewOnlyLibDl.status, 403);

  // Download-only phone sees viewable: false, cannot view HTML, can download VCF.
  const dlHeaders = { host: fx.remoteHost, [phoneTokenHeader]: dlOnly.token };
  const dlOutputs = JSON.parse((await sendRaw(fx.baseURL, "/api/next/jobs/qc-done/outputs", { headers: dlHeaders })).body);
  assert.equal(dlOutputs.files[0].viewable, false);
  const dlOnlyView = await sendRaw(fx.baseURL, `${htmlUrl}/view`, { headers: dlHeaders });
  assert.equal(dlOnlyView.status, 403);
  assert.equal(JSON.parse(dlOnlyView.body).code, "phone_permission_denied");
  assert.equal((await sendRaw(fx.baseURL, `${vcfUrl}/download`, { headers: dlHeaders })).status, 200);

  // Unpaired requests (no token, bad token, wrong secret for real id, duplicate cookie) are refused with 401.
  const realId = full.session.id;
  for (const headers of [
    { host: fx.remoteHost },
    { host: fx.remoteHost, [phoneTokenHeader]: "not-a-valid-token" },
    { host: fx.remoteHost, [phoneTokenHeader]: `${realId}.${"A".repeat(43)}` },
    { host: fx.remoteHost, cookie: `wgse_phone=${full.token}; wgse_phone=${otherPhone.token}` },
  ]) {
    assert.equal((await sendRaw(fx.baseURL, `${htmlUrl}/view`, { headers })).status, 401);
  }

  // Mint navigation grants before testing cross-path reuse, revocation and expiry.
  const fullGrant = ((await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    method: "POST",
    headers: { host: fx.remoteHost, [phoneTokenHeader]: full.token, "content-type": "application/json" },
  })).headers["set-cookie"]?.[0] ?? "").split(";")[0];
  const otherGrant = ((await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    method: "POST",
    headers: { host: fx.remoteHost, [phoneTokenHeader]: otherPhone.token, "content-type": "application/json" },
  })).headers["set-cookie"]?.[0] ?? "").split(";")[0];

  // Cross-path reuse and invalid desktop/phone header mixing are refused.
  assert.equal((await sendRaw(fx.baseURL, `${vcfUrl}/download`, { headers: { host: fx.remoteHost, cookie: fullGrant } })).status, 401);
  assert.equal((await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    headers: { host: fx.remoteHost, cookie: fullGrant, "x-gfc-token": "wrong" },
  })).status, 401);
  assert.equal((await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    headers: { host: fx.remoteHost, cookie: fullGrant, [phoneTokenHeader]: "wrong" },
  })).status, 401);

  // Expiry immediately invalidates both direct phone tokens and previously issued wgse_file grants.
  fx.advanceTime(31_000);
  const expiredDirect = await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    headers: { host: fx.remoteHost, [phoneTokenHeader]: full.token },
  });
  assert.equal(expiredDirect.status, 401);
  assert.equal(JSON.parse(expiredDirect.body).code, "phone_session_expired");
  const expiredGrant = await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    headers: { host: fx.remoteHost, cookie: fullGrant },
  });
  assert.equal(expiredGrant.status, 401);
  assert.equal(JSON.parse(expiredGrant.body).code, "phone_session_expired");
  const expiredPage = await sendRaw(fx.baseURL, "/next/", {
    headers: { host: fx.remoteHost, cookie: phoneCookieHeader(full.token, 60).split(";")[0] },
  });
  assert.doesNotMatch(expiredPage.body, new RegExp(desktopToken));
  assert.ok(expiredPage.body.includes('<meta name="wgse-phone-session" content="expired">'));

  // Revocation immediately invalidates direct tokens and previously issued wgse_file grants,
  // without affecting other paired devices.
  assert.equal(fx.phoneAccess.revoke(otherPhone.session.id), true);
  const revokedDirect = await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    headers: { host: fx.remoteHost, [phoneTokenHeader]: otherPhone.token },
  });
  assert.equal(revokedDirect.status, 401);
  assert.equal(JSON.parse(revokedDirect.body).code, "phone_session_revoked");
  const revokedGrant = await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    headers: { host: fx.remoteHost, cookie: otherGrant },
  });
  assert.equal(revokedGrant.status, 401);
  assert.equal(JSON.parse(revokedGrant.body).code, "phone_session_revoked");
  // Still-active viewOnly phone continues working.
  assert.equal((await sendRaw(fx.baseURL, `${htmlUrl}/view`, { headers: viewHeaders })).status, 200);
});

test("#2178: paired phone sessions cannot escape allowed roots, follow symlinks, read job logs, or call local routes", async (t) => {
  const fx = await createPhoneFixture(t);
  const { token } = fx.phoneAccess.pair({ label: "Loopback-Test Phone", lifetimeMs: 60_000 });
  // Intentionally send on loopback Host to prove phone auth never elevates to local desktop.
  const loopbackHost = new URL(fx.baseURL).host;
  const headers = { host: loopbackHost, [phoneTokenHeader]: token };
  const jsonPost = { method: "POST", headers: { ...headers, "content-type": "application/json" } };

  const outputs = JSON.parse((await sendRaw(fx.baseURL, "/api/next/jobs/qc-done/outputs", { headers })).body);
  const [htmlUrl, , , , outsideUrl, symlinkUrl, dirUrl] = outputs.files.map(
    ({ receipt }) => `/api/next/files/jobs/qc-done/${receipt}`,
  );

  // Unknown opaque IDs and running jobs are refused with 404; path-traversal shapes fail closed at the allow-list (403).
  for (const [suffix, expectedStatus] of [
    [`/jobs/qc-live/${outputs.files[0].receipt}/view`, 404],
    [`/jobs/qc-done/${"B".repeat(43)}/view`, 404],
    [`/library/${"0".repeat(64)}/download`, 404],
    ["/jobs/qc-done/%2e%2e%2fsecret.txt/view", 403],
    ["/jobs/qc-done/%2Fetc%2Fpasswd/download", 403],
    [`/jobs/qc-done/x/%2e%2e/${outputs.files[0].receipt}/view`, 404],
  ]) {
    assert.equal((await sendRaw(fx.baseURL, `/api/next/files${suffix}`, { headers })).status, expectedStatus);
  }

  // Outside allowed roots, symlink escape, and directories are refused with 403.
  assert.equal((await sendRaw(fx.baseURL, `${outsideUrl}/download`, { headers })).status, 403);
  assert.equal((await sendRaw(fx.baseURL, `${dirUrl}/download`, { headers })).status, 403);
  if (process.platform !== "win32") {
    assert.equal((await sendRaw(fx.baseURL, `${symlinkUrl}/download`, { headers })).status, 403);
  }

  // Native actions, job logs, mutations, and /v1/* are refused with 403 even on loopback.
  for (const [endpoint, options] of [
    [`${htmlUrl}/open`, jsonPost],
    [`${htmlUrl}/reveal`, jsonPost],
    [`${htmlUrl}/save`, jsonPost],
    ["/api/next/jobs/qc-done/log", { headers }],
    ["/api/next/files/logs/qc-done/download", { headers }],
    ["/api/next/files/logs/qc-done/download", jsonPost],
    ["/api/next/files/logs/qc-done/save", jsonPost],
    ["/api/next/jobs/qc-done", { method: "DELETE", headers }],
    ["/api/next/jobs/qc-done/coverage", { headers }],
    ["/api/next/jobs/qc-done/provenance", { headers }],
    ["/api/next/settings/save", { ...jsonPost, body: JSON.stringify({ values: {} }) }],
    ["/api/path/pick", { ...jsonPost, body: "{}" }],
    ["/api/shutdown", { ...jsonPost, body: "{}" }],
    ["/v1/jobs", { headers }],
    ["/v1/library", { headers }],
  ]) {
    const res = await sendRaw(fx.baseURL, endpoint, options);
    assert.equal(res.status, 403, `Expected 403 for ${options.method ?? "GET"} ${endpoint}, got ${res.status}`);
    assert.doesNotMatch(res.body, /private-job-log/);
  }

  // Cross-origin and non-JSON POST requests are refused for phone sessions too.
  assert.equal((await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    method: "POST",
    headers: { ...headers, "content-type": "text/plain" },
  })).status, 415);
  assert.equal((await sendRaw(fx.baseURL, `${htmlUrl}/view`, {
    method: "POST",
    headers: { ...headers, "content-type": "application/json", origin: "http://evil.example" },
  })).status, 403);

  // Emptying allowed roots revokes file access immediately.
  fx.setAllowedRoots([]);
  assert.equal((await sendRaw(fx.baseURL, `${htmlUrl}/view`, { headers })).status, 403);
});
