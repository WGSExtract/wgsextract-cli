import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { readFileSync, statSync } from "node:fs";
import { chmod, cp, mkdir, mkdtemp, readFile, realpath, rename, rm, stat, symlink, truncate, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest } from "node:http";
import { createRequire, syncBuiltinESMExports } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { parse as parseToml } from "smol-toml";
import { dataEnvironment } from "./workspace-fixture.mjs";

const { createRequestHandler } = await import("../dist/web/src/server/routes.js");
const { RemoteAccessStore } = await import("../dist/web/src/server/remote-access.js");
const { buildRemoteAddresses } = await import("../dist/web/src/server/remote-addresses.js");
const { createRemoteListener } = await import("../dist/web/src/server/remote-listener.js");
const { isLocalDesktopRequest, isTrustedDesktopRequest, markRemoteListenerRequest } = await import("../dist/web/src/server/request-guard.js");
const { isRemoteAccessSuppressed, syncRemoteListenerFromConfig } = await import("../dist/web/src/server/routes/remote-access.js");
const { hashRemotePassword, passwordFingerprint, verifyRemotePassword } = await import("../dist/web/src/server/remote-access-config.js");
const { appSettingsPath } = await import("../dist/web/src/server/workspace-location.js");
const { recordWorkspaceMove, registerUsersWorkspace, usersWorkspaceFor } = await import("../dist/web/src/server/users-workspace.js");
const { systemNetworkCost } = await import("../dist/web/src/server/network-cost/detector.js");

const apiToken = "test-desktop-token-0123456789abcdefghijklmnop";

function wgsManifest() {
    return {
        id: "wgs-extract",
        displayName: "WGS Extract",
        version: "1.0.0",
        pages: [
            {
                id: "settings",
                title: "Settings",
                sections: [
                    {
                        id: "settings",
                        controls: [
                            {
                                id: "wgs_settings",
                                kind: "configEditor",
                                label: "Settings",
                                configFile: { path: "{{usersWorkspace}}/config.toml" },
                                settings: [
                                    { id: "keep_awake", key: "keep_awake", label: "Keep awake", value: false },
                                    { id: "output_directory", key: "output_directory", label: "Output", kind: "path", value: "" },
                                ],
                            },
                        ],
                    },
                ],
            },
        ],
    };
}

async function rawRequest(baseURL, target, { method = "GET", headers = {}, body } = {}) {
    const payload = body === undefined
        ? undefined
        : (Buffer.isBuffer(body) || typeof body === "string" ? body : JSON.stringify(body));
    return new Promise((resolve, reject) => {
        const req = httpRequest(baseURL, {
            path: target,
            method,
            headers: {
                ...(payload !== undefined ? { "content-length": Buffer.byteLength(payload) } : {}),
                ...headers,
            },
        }, async (response) => {
            try {
                const chunks = [];
                for await (const chunk of response) chunks.push(chunk);
                const buffer = Buffer.concat(chunks);
                const text = buffer.toString("utf8");
                resolve({
                    status: response.statusCode,
                    headers: response.headers,
                    buffer,
                    text,
                    json() { return JSON.parse(text); },
                });
            } catch (error) {
                reject(error);
            }
        });
        req.on("error", reject);
        if (payload !== undefined) req.write(payload);
        req.end();
    });
}

async function setupServer(t, {
    allowedFiles = true,
    expiryCheckIntervalMs,
    remoteAccessCrypto,
    moveWorkspace,
    remoteListener,
} = {}) {
    t.mock.method(systemNetworkCost, "detect", async () => "unconstrained");
    const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-remote-access-"));
    for (const [key, value] of Object.entries(dataEnvironment(tempRoot))) {
        const original = process.env[key];
        process.env[key] = value;
        t.after(() => {
            if (original === undefined) delete process.env[key];
            else process.env[key] = original;
        });
    }
    t.after(async () => {
        await rm(tempRoot, { force: true, recursive: true });
    });

    await mkdir(path.join(tempRoot, "next", "assets"), { recursive: true });
    await mkdir(path.join(tempRoot, "web"), { recursive: true });
    await writeFile(path.join(tempRoot, "index.html"), '<!doctype html><head><meta name="gfc-api-token" content=""></head><body>classic</body>\n');
    await writeFile(path.join(tempRoot, "web", "viewer.html"), '<!doctype html><head><meta name="gfc-api-token" content=""></head><body>viewer</body>\n');
    await cp(new URL("../../next/index.html", import.meta.url), path.join(tempRoot, "next", "index.html"));
    await writeFile(path.join(tempRoot, "next", "assets", "app.js"), "console.log('next');\n");
    await mkdir(path.dirname(appSettingsPath()), { recursive: true });
    await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "deferred", ui: "next" }));

    const allowedRoot = path.join(await realpath(tempRoot), "allowed");
    await mkdir(allowedRoot, { recursive: true });
    const reportPath = path.join(allowedRoot, "report.html");
    const vcfPath = path.join(allowedRoot, "variants.vcf.gz");
    const largePath = path.join(allowedRoot, "large-download.bin");
    const outsidePath = path.join(await realpath(tempRoot), "secret.txt");
    const linkPath = path.join(allowedRoot, "escape.txt");
    await writeFile(reportPath, "<!doctype html><h1>QC Report</h1><script>alert(1)</script>");
    await writeFile(vcfPath, "vcf-binary-payload-bytes");
    await writeFile(largePath, "start");
    await truncate(largePath, 32 * 1024 * 1024);
    await writeFile(outsidePath, "top-secret-outside-root");
    if (process.platform !== "win32") await symlink(outsidePath, linkPath);

    const libraryId = createHash("sha256").update(vcfPath).digest("hex");
    const largeLibraryId = createHash("sha256").update(largePath).digest("hex");
    const onlineOnlyPath = path.join(allowedRoot, "cloud-only.vcf.gz");
    await writeFile(onlineOnlyPath, "cloud-placeholder");
    const onlineOnlyLibraryId = createHash("sha256").update(onlineOnlyPath).digest("hex");
    const personId = "a".repeat(32);
    const photoPng = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00]);
    const photoEtag = '"remote-photo-v1"';
    const outputs = [
        { path: reportPath },
        { path: vcfPath },
        { path: outsidePath },
        ...(process.platform !== "win32" ? [{ path: linkPath }] : []),
    ];
    let allowedPaths = allowedFiles ? [allowedRoot] : [];
    const cliToken = "fake-cli-bearer-token-never-exposed";
    const sseClients = new Set();
    const upstreamRequests = [];
    const upstream = createServer((req, res) => {
        if (req.headers.authorization !== `Bearer ${cliToken}`) {
            res.writeHead(401).end();
            return;
        }
        upstreamRequests.push(`${req.method} ${req.url}`);
        if (req.url?.startsWith(`/v1/library/people/${personId}/photo`) && (req.method === "GET" || req.method === "HEAD")) {
            if (req.headers["if-none-match"] === photoEtag) {
                res.writeHead(304, { etag: photoEtag }).end();
                return;
            }
            res.writeHead(200, {
                "content-type": "image/png",
                "content-length": String(photoPng.length),
                etag: photoEtag,
            });
            res.end(req.method === "HEAD" ? undefined : photoPng);
            return;
        }
        if (req.url?.startsWith("/v1/jobs/qc1/events")) {
            res.writeHead(200, {
                "content-type": "text/event-stream",
                "cache-control": "no-store",
            });
            res.write('event: status\nid: 1\ndata: {"status":"running"}\n\n');
            sseClients.add(res);
            res.on("close", () => sseClients.delete(res));
            return;
        }
        res.setHeader("content-type", "application/json");
        if (req.url === "/v1") {
            res.end(JSON.stringify({ allowed_paths: allowedPaths }));
            return;
        }
        if (req.url === "/v1/library") {
            res.end(JSON.stringify({
                people: [{ id: "p1", name: "Alice", files: [{ id: libraryId, name: "variants.vcf.gz", kind: "VCF", size_bytes: 24, status: "ready" }] }],
                unassigned: [],
            }));
            return;
        }
        if (req.url === "/v1/library?include_unlisted=1") {
            res.end(JSON.stringify({
                people: [{
                    id: "p1",
                    name: "Alice",
                    files: [
                        { id: libraryId, name: "variants.vcf.gz", location: vcfPath, size_bytes: 24, status: "ready" },
                        { id: largeLibraryId, name: "large-download.bin", location: largePath, size_bytes: 32 * 1024 * 1024, status: "ready" },
                        { id: onlineOnlyLibraryId, name: "cloud-only.vcf.gz", location: onlineOnlyPath, size_bytes: 17, status: "online_only" },
                    ],
                }],
                unassigned: [],
            }));
            return;
        }
        if (req.url?.startsWith("/v1/jobs?detail=1")) {
            res.end(JSON.stringify({ jobs: [{ id: "qc1", op: "qc", status: "succeeded", created: "2026-12-06T00:00:00Z" }] }));
            return;
        }
        if (req.url === "/v1/jobs/qc1" || req.url?.startsWith("/v1/jobs/qc1?")) {
            res.end(JSON.stringify({ id: "qc1", op: "qc", status: "succeeded", result: { outputs } }));
            return;
        }
        res.end(JSON.stringify({ ok: true }));
    }).listen(0, "127.0.0.1");
    await once(upstream, "listening");
    t.after(() => {
        for (const client of sseClients) client.destroy();
        upstream.closeAllConnections();
        return new Promise((resolve) => upstream.close(resolve));
    });
    const upstreamAddress = {
        url: `http://127.0.0.1:${upstream.address().port}/v1`,
        token: cliToken,
        concurrentJobEvents: true,
    };

    let nowMs = Date.parse("2026-12-06T12:00:00.000Z");
    const remoteAccessStore = new RemoteAccessStore({
        storePath: () => path.join(tempRoot, "remote-sessions.json"),
        now: () => nowMs,
        ...(expiryCheckIntervalMs !== undefined ? { expiryCheckIntervalMs } : {}),
    });
    const manifest = wgsManifest();
    const context = {
        addDevReloadClient() {},
        apiToken,
        appVersion: "1.2.3",
        bundleRoot: tempRoot,
        defaultLocale: "en",
        distRoot: tempRoot,
        dynamicActions: new Map(),
        enableDevReload: true,
        devReloadId: "dev-reload-1",
        hostnames: ["phone.test"],
        jobServer: { activeAddress: () => upstreamAddress, address: async () => upstreamAddress },
        localizedBundleLoader: { async load() { return { manifest, labels: {} }; } },
        async loadBundle() { return {}; },
        ...(moveWorkspace ? { moveWorkspace } : { async moveWorkspace() {} }),
        manifest,
        maxBodyBytes: 1_048_576,
        remoteAccessStore,
        ...(remoteAccessCrypto ? { remoteAccessCrypto } : {}),
        ...(remoteListener ? { remoteListener } : {}),
        repoRoot: path.resolve(".."),
        async runProcess() { return { exitCode: 0, stdout: "", stderr: "" }; },
        shutdown() {},
        sourceBundleRoot: tempRoot,
        webRoot: tempRoot,
    };

    const handler = createRequestHandler(context);
    const server = createServer(handler).listen(0, "127.0.0.1");
    await once(server, "listening");
    t.after(() => {
        server.closeAllConnections();
        return new Promise((resolve) => server.close(resolve));
    });
    const port = server.address().port;
    const baseURL = `http://127.0.0.1:${port}`;
    const remoteHost = `phone.test:${port}`;
    const configFile = path.join(usersWorkspaceFor(tempRoot), "config.toml");

    return {
        baseURL,
        port,
        remoteHost,
        configFile,
        libraryId,
        largeLibraryId,
        onlineOnlyLibraryId,
        personId,
        photoPng,
        photoEtag,
        upstreamRequests,
        tempRoot,
        context,
        handler,
        remoteAccessStore,
        sseClients,
        pushJobEvent(seq, stage) {
            for (const client of sseClients) {
                client.write(`event: progress\nid: ${seq}\ndata: ${JSON.stringify({ stage })}\n\n`);
            }
        },
        advanceMs(ms) { nowMs += ms; },
        setAllowedPaths(paths) { allowedPaths = paths; },
        desktop(target, { method = "POST", body = {}, headers = {} } = {}) {
            return rawRequest(baseURL, target, {
                method,
                body: method === "POST" ? body : undefined,
                headers: {
                    "x-gfc-token": apiToken,
                    ...(method === "POST" ? { "content-type": "application/json" } : {}),
                    ...headers,
                },
            });
        },
        remote(target, { method = "GET", body, cookie, headers = {}, https = false } = {}) {
            const scheme = https ? "https" : "http";
            const host = https ? "phone.test" : remoteHost;
            return rawRequest(baseURL, target, {
                method,
                body,
                headers: {
                    host,
                    ...(https ? { "x-forwarded-proto": "https" } : {}),
                    ...(method === "POST" ? { "content-type": "application/json", origin: `${scheme}://${host}` } : {}),
                    ...(cookie ? { cookie } : {}),
                    ...headers,
                },
            });
        },
    };
}

function cookiePair(setCookieHeader) {
    const raw = Array.isArray(setCookieHeader) ? setCookieHeader[0] : setCookieHeader;
    return raw?.split(";", 1)[0];
}

test("#2260: remote access is off by default and refuses non-desktop clients without leaking desktop token", async (t) => {
    const env = await setupServer(t);

    // Desktop works normally and sees remote access disabled.
    const status = await env.desktop("/api/remote-access/status", { method: "GET" });
    assert.equal(status.status, 200);
    assert.deepEqual(status.json(), {
        enabled: false,
        hasPassword: false,
        remote: false,
        hostName: status.json().hostName,
        pendingRevocations: false,
        signOutAllNotDurable: false,
        sessions: [],
        sessionsUnreadable: false,
        remoteListening: false,
        remoteUrls: [],
    });
    const desktopNext = await rawRequest(env.baseURL, "/next/");
    assert.equal(desktopNext.status, 200);
    assert.ok(desktopNext.text.includes(`<meta name="gfc-api-token" content="${apiToken}">`));

    // Every non-desktop page & auth route is refused when off, and never leaks apiToken.
    for (const target of [
        "/",
        "/next",
        "/next/",
        "/next/people/alice-abc123",
        "/sign-in",
        "/classic/",
        "/index.html",
        "/viewer",
        "/viewer/context",
        "/next/assets/app.js",
        "/api/remote-access/status",
    ]) {
        const res = await env.remote(target);
        assert.equal(res.status, 403, `Expected 403 for remote GET ${target}`);
        assert.ok(!res.text.includes(apiToken), `Desktop token leaked on ${target}`);
    }
    const loginOff = await env.remote("/api/remote-access/login", { method: "POST", body: { password: "secret-password" } });
    assert.equal(loginOff.status, 403);
    assert.equal(loginOff.json().code, "remote_access_disabled");
});

test("#2260: enabling stores scrypt hash in config.toml, login sets secure cookie flags, and wrong passwords rate-limit", async (t) => {
    const env = await setupServer(t);
    await mkdir(path.dirname(env.configFile), { recursive: true });
    await writeFile(env.configFile, 'threads = 4\nkeep_awake = true\n');

    // Short password rejected.
    const shortRes = await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "short" } });
    assert.equal(shortRes.status, 400);
    assert.equal(shortRes.json().code, "password_too_short");

    // Non-desktop cannot enable remote access even with desktop token header.
    const remoteEnable = await env.remote("/api/remote-access/config", {
        method: "POST",
        body: { action: "enable", password: "correct-horse-battery" },
        headers: { "x-gfc-token": apiToken },
    });
    assert.equal(remoteEnable.status, 403);

    // Desktop enables remote access.
    const enabled = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "correct-horse-battery" },
    });
    assert.equal(enabled.status, 200);
    assert.deepEqual(enabled.json(), {
        enabled: true,
        hasPassword: true,
        sessions: [],
        remoteListening: false,
        remoteUrls: [],
    });

    // Verify config.toml has scrypt hash, not plaintext, and preserves existing settings.
    const rawToml = await readFile(env.configFile, "utf8");
    assert.ok(!rawToml.includes("correct-horse-battery"), "Plaintext password must never be saved");
    const parsed = parseToml(rawToml);
    assert.equal(parsed.threads, 4);
    assert.equal(parsed.keep_awake, true);
    assert.equal(parsed.remote_access.enabled, true);
    assert.match(parsed.remote_access.password_hash, /^scrypt\$ln=15,r=8,p=1\$[A-Za-z0-9_-]+\$[A-Za-z0-9_-]+$/);

    // Non-desktop / redirects to /next/, and /next/* deep links + /sign-in serve page WITHOUT desktop token.
    const rootRedirect = await env.remote("/");
    assert.equal(rootRedirect.status, 302);
    assert.equal(rootRedirect.headers.location, "/next/");
    for (const pagePath of ["/next", "/next/", "/next/people/alice-abc123", "/next/jobs/qc1", "/next/settings", "/sign-in"]) {
        const page = await env.remote(pagePath);
        assert.equal(page.status, 200, `Expected 200 for remote GET ${pagePath}`);
        assert.ok(!page.text.includes(apiToken), `${pagePath} must never contain desktop apiToken`);
        assert.ok(page.text.includes('<meta name="gfc-api-token" content="">'));
        assert.ok(page.text.includes('<meta name="wgse-remote-access" content="1">'));
    }
    assert.equal((await env.remote("/next/assets/missing.js")).status, 404);
    assert.equal((await env.remote("/next/assets/not-allowed.html")).status, 404);

    // CSRF / Origin / Host / Content-Type checks on login.
    const badOrigin = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "correct-horse-battery" },
        headers: { origin: "http://evil.example" },
    });
    assert.equal(badOrigin.status, 403);
    assert.equal(badOrigin.json().code, "bad_origin");

    const badHost = await rawRequest(env.baseURL, "/api/remote-access/login", {
        method: "POST",
        body: { password: "correct-horse-battery" },
        headers: { host: `evil.example:${env.port}`, "content-type": "application/json" },
    });
    assert.equal(badHost.status, 403);
    assert.equal(badHost.json().code, "bad_host");

    const badMediaType = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: "password=correct-horse-battery",
        headers: { "content-type": "application/x-www-form-urlencoded" },
    });
    assert.equal(badMediaType.status, 415);

    // Wrong password rate limiting: 5 failures -> 401, 6th -> 429 with Retry-After.
    for (let i = 0; i < 5; i += 1) {
        const fail = await env.remote("/api/remote-access/login", { method: "POST", body: { password: "wrong-password" } });
        assert.equal(fail.status, 401);
        assert.equal(fail.headers["set-cookie"], undefined);
    }
    const limited = await env.remote("/api/remote-access/login", { method: "POST", body: { password: "correct-horse-battery" } });
    assert.equal(limited.status, 429);
    assert.equal(limited.json().code, "rate_limited");
    assert.ok(Number(limited.headers["retry-after"]) > 0);

    // Advance past the 15-minute window: login succeeds on HTTP (no Secure flag).
    env.advanceMs(16 * 60 * 1000);
    const httpLogin = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "correct-horse-battery" },
        headers: { "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1" },
    });
    assert.equal(httpLogin.status, 200);
    assert.equal(httpLogin.json().authenticated, true);
    assert.equal(httpLogin.json().session.device, "iPhone · Safari");
    const httpCookie = String(httpLogin.headers["set-cookie"]);
    assert.match(httpCookie, /^wgse_session=[a-f0-9]{32}\.[A-Za-z0-9_-]{43}; Path=\/; Max-Age=2592000; HttpOnly; SameSite=Strict$/);
    assert.ok(!httpCookie.includes("Secure"));

    // Over HTTPS (loopback reverse proxy with X-Forwarded-Proto: https), Secure flag is added.
    const httpsBadOrigin = await env.remote("/api/remote-access/login", {
        method: "POST",
        https: true,
        body: { password: "correct-horse-battery" },
        headers: { origin: "http://phone.test" },
    });
    assert.equal(httpsBadOrigin.status, 403);
    assert.equal(httpsBadOrigin.json().code, "bad_origin");

    const httpsLogin = await env.remote("/api/remote-access/login", {
        method: "POST",
        https: true,
        body: { password: "correct-horse-battery" },
        headers: { "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/130.0.0.0 Safari/537.36" },
    });
    assert.equal(httpsLogin.status, 200);
    const httpsCookie = String(httpsLogin.headers["set-cookie"]);
    assert.match(httpsCookie, /^wgse_session=[a-f0-9]{32}\.[A-Za-z0-9_-]{43}; Path=\/; Max-Age=2592000; HttpOnly; SameSite=Strict; Secure$/);

    // Duplicate session cookie is rejected.
    const pair = cookiePair(httpCookie);
    const dupRes = await env.remote("/api/next/library", { cookie: `${pair}; ${pair}` });
    assert.equal(dupRes.status, 401);
});

test("#2260: remote session can browse Library and view/download allowed results, but is refused token pages, jobs, settings, and removals", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "correct-horse-battery" } });
    const login = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "correct-horse-battery" },
        headers: { "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1" },
    });
    assert.equal(login.status, 200);
    const cookie = cookiePair(login.headers["set-cookie"]);

    // Allowed: status, remote-safe settings (no local paths), library, jobs read, outputs, view/download.
    const status = await env.remote("/api/remote-access/status", { cookie });
    assert.equal(status.status, 200);
    assert.equal(status.json().authenticated, true);

    const settings = await env.remote("/api/next/settings", { method: "POST", body: {}, cookie });
    assert.equal(settings.status, 200);
    assert.equal(settings.json().remote, true);
    assert.equal(settings.json().workspace, "");
    assert.equal(settings.json().allowedRoots, undefined);
    assert.equal(settings.json().remoteSession.id, login.json().session.id);

    const library = await env.remote("/api/next/library", { cookie });
    assert.equal(library.status, 200);
    assert.equal(library.json().people[0].name, "Alice");
    assert.equal(library.json().people[0].files[0].location, undefined);

    const jobs = await env.remote("/api/next/jobs", { cookie });
    assert.equal(jobs.status, 200);
    assert.equal(jobs.json().jobs[0].id, "qc1");

    const outputsRes = await env.remote("/api/next/jobs/qc1/outputs", { cookie });
    assert.equal(outputsRes.status, 200);
    const outputs = outputsRes.json();
    assert.equal(outputs.folderReceipt, undefined);
    const [reportFile, vcfFile, outsideFile, linkFile] = outputs.files;
    assert.equal(reportFile.viewable, true);
    assert.equal(vcfFile.viewable, false);

    // Prepare + View allowed HTML report (sandboxed CSP) and Download allowed VCF (with Range).
    const viewPath = `/api/next/files/jobs/qc1/${reportFile.receipt}/view`;
    const prepView = await env.remote(viewPath, { method: "POST", cookie });
    assert.equal(prepView.status, 200);
    const fileGrant = cookiePair(prepView.headers["set-cookie"]);
    assert.ok(String(prepView.headers["set-cookie"]).includes("HttpOnly"));
    assert.ok(String(prepView.headers["set-cookie"]).includes("SameSite=Strict"));

    // File grant alone (without live wgse_session) MUST fail!
    assert.equal((await env.remote(viewPath, { cookie: fileGrant })).status, 401);

    const viewed = await env.remote(viewPath, { cookie: `${cookie}; ${fileGrant}` });
    assert.equal(viewed.status, 200);
    assert.match(String(viewed.headers["content-security-policy"]), /^sandbox; default-src 'none'/);
    assert.match(viewed.text, /QC Report/);

    const dlPath = `/api/next/files/library/${env.libraryId}/download`;
    const prepDl = await env.remote(dlPath, { method: "POST", cookie });
    assert.equal(prepDl.status, 200);
    const dlGrant = cookiePair(prepDl.headers["set-cookie"]);
    const downloaded = await env.remote(dlPath, {
        cookie: `${cookie}; ${dlGrant}`,
        headers: { range: "bytes=0-9" },
    });
    assert.equal(downloaded.status, 206);
    assert.equal(downloaded.text, "vcf-binary");

    // Outside allowed roots and symlink escapes remain refused (403).
    assert.equal((await env.remote(`/api/next/files/jobs/qc1/${outsideFile.receipt}/download`, { cookie })).status, 403);
    if (linkFile) {
        assert.equal((await env.remote(`/api/next/files/jobs/qc1/${linkFile.receipt}/download`, { cookie })).status, 403);
    }

    // Refused token-bearing pages (403), and /next/ never contains desktop apiToken.
    for (const tokenPage of ["/classic/", "/index.html", "/viewer", "/viewer/context", "/dev/reload"]) {
        const res = await env.remote(tokenPage, { cookie });
        assert.equal(res.status, 403, `Remote session must be refused ${tokenPage}`);
        assert.ok(!res.text.includes(apiToken), `Desktop token leaked on ${tokenPage}`);
    }
    // Proxied loopback traffic carrying a remote session cookie is refused token pages!
    for (const tokenPage of ["/classic/", "/viewer"]) {
        const proxiedWithSession = await rawRequest(env.baseURL, tokenPage, {
            headers: { cookie, "x-forwarded-proto": "https" },
        });
        assert.equal(proxiedWithSession.status, 403, `Proxied loopback remote session must be refused ${tokenPage}`);
        assert.ok(!proxiedWithSession.text.includes(apiToken));
    }
    // Signed-in remote devices receive the app shell for /next/* deep links without the desktop token.
    for (const deepPath of ["/next/people/alice-abc123", "/next/jobs/qc1", "/next/settings"]) {
        const deepRes = await env.remote(deepPath, { cookie });
        assert.equal(deepRes.status, 200, `Expected 200 for signed-in remote GET ${deepPath}`);
        assert.ok(!deepRes.text.includes(apiToken), `${deepPath} must never contain desktop apiToken`);
        assert.ok(deepRes.text.includes('<meta name="wgse-remote-access" content="1">'));
    }
    const proxiedNextWithSession = await rawRequest(env.baseURL, "/next/", {
        headers: { cookie, "x-forwarded-proto": "https" },
    });
    assert.equal(proxiedNextWithSession.status, 200);
    assert.ok(!proxiedNextWithSession.text.includes(apiToken));
    // Direct desktop loopback traffic is NOT locked out by a port-shared wgse_session cookie (#2647).
    const desktopNextWithSession = await rawRequest(env.baseURL, "/next/", { headers: { cookie } });
    assert.equal(desktopNextWithSession.status, 200);
    assert.ok(desktopNextWithSession.text.includes(`<meta name="gfc-api-token" content="${apiToken}">`));

    // Refused job submissions (403).
    for (const [method, target, body] of [
        ["POST", "/v1/ops/info", { input: "/tmp/a.bam" }],
        ["POST", "/v1/jobs/analysis-batch", { items: [] }],
        ["POST", "/v1/jobs/qc1/rerun", {}],
        ["POST", "/api/run/stream", { actionID: "run" }],
    ]) {
        const res = await env.remote(target, { method, body, cookie });
        assert.equal(res.status, 403, `Remote session must be refused ${method} ${target}`);
    }

    // Refused removals (403).
    const fakeHex64 = "a".repeat(64);
    const fakeHex32 = "b".repeat(32);
    for (const [method, target, body] of [
        ["DELETE", "/api/next/jobs/qc1", undefined],
        ["DELETE", "/v1/jobs/qc1", undefined],
        ["POST", `/v1/library/people/${fakeHex32}/remove`, { version: fakeHex64, confirmed: true }],
        ["POST", `/v1/library/files/${fakeHex64}/visibility`, { version: fakeHex64, confirmed: true, listed: false }],
        ["DELETE", `/v1/working-copies/${fakeHex64}`, undefined],
        ["POST", "/v1/job-history/remove", { ids: ["qc1"] }],
        ["POST", "/api/next/references/remove", { code: "hs38" }],
        ["POST", "/api/uninstall/stream", {}],
        ["POST", "/v1/ops/bam/remove-source", {}],
    ]) {
        const res = await env.remote(target, { method, body, cookie });
        assert.equal(res.status, 403, `Remote session must be refused removal ${method} ${target}`);
    }

    // Refused settings changes, remote-access admin, logs, and native desktop actions (403).
    for (const [method, target, body] of [
        ["POST", "/api/next/settings/save", { path: env.configFile, target: env.configFile, values: { keep_awake: false } }],
        ["POST", "/api/next/settings/allowed-roots", { action: "add", folder: "/tmp", expected: [] }],
        ["POST", "/api/config/save", { controlID: "wgs_settings", values: {} }],
        ["POST", "/api/network-settings", { mode: "full" }],
        ["POST", "/api/ui-preference", { ui: "classic" }],
        ["POST", "/api/remote-access/config", { action: "disable" }],
        ["POST", "/api/remote-access/sessions/revoke", { all: true }],
        ["POST", `/api/next/files/jobs/qc1/${reportFile.receipt}/open`, undefined],
        ["POST", `/api/next/files/jobs/qc1/${reportFile.receipt}/reveal`, undefined],
        ["POST", `/api/next/files/jobs/qc1/${reportFile.receipt}/save`, undefined],
        ["GET", "/api/next/jobs/qc1/log", undefined],
        ["POST", "/api/path/pick", { kind: "directory" }],
        ["POST", "/api/path/pick", { kind: "directory", newRoot: true, selection: "/tmp" }],
        ["POST", "/api/path/pick", { kind: "bundle", selection: "/tmp/manifest.json" }],
        ["GET", "/v1/browse?picker=1&files=all", undefined],
        ["POST", "/api/viewer/remote/import", { title: "Choose", selection: { root: fakeHex64, path: "config.toml" } }],
        ["POST", `/api/next/files/jobs/qc1/${reportFile.receipt}/save`, { folder: { root: fakeHex64, path: "" }, filename: "copy.html" }],
        ["POST", "/api/shutdown", {}],
    ]) {
        const res = await env.remote(target, { method, body, cookie });
        assert.equal(res.status, 403, `Remote session must be refused ${method} ${target}`);
    }
});

test("#2260: session revoke, password change, and disabling revoke active sessions and file grants", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "initial-password-1" } });

    const loginA = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "initial-password-1" },
        headers: { "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1" },
    });
    const loginB = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "initial-password-1" },
        headers: { "user-agent": "Mozilla/5.0 (Linux; Android 15) Chrome/130.0.0.0 Mobile Safari/537.36" },
    });
    const cookieA = cookiePair(loginA.headers["set-cookie"]);
    const cookieB = cookiePair(loginB.headers["set-cookie"]);
    const idA = loginA.json().session.id;
    const idB = loginB.json().session.id;

    // Mint a file navigation grant for session A.
    const dlPath = `/api/next/files/library/${env.libraryId}/download`;
    const prepA = await env.remote(dlPath, { method: "POST", cookie: cookieA });
    const grantA = cookiePair(prepA.headers["set-cookie"]);
    assert.equal((await env.remote(dlPath, { cookie: `${cookieA}; ${grantA}` })).status, 200);

    // Desktop lists both sessions (device + lastSeenAt, never secret/hash).
    const listed = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.equal(listed.sessions.length, 2);
    const devices = listed.sessions.map((s) => s.device).sort();
    assert.deepEqual(devices, ["Android · Chrome", "iPhone · Safari"]);
    for (const session of listed.sessions) {
        assert.ok(session.lastSeenAt);
        assert.equal(session.secretHash, undefined);
        assert.equal(session.passwordFingerprint, undefined);
    }

    // Revoking session A invalidates A and its file grant, while B keeps working.
    const revokedA = await env.desktop("/api/remote-access/sessions/revoke", { body: { id: idA } });
    assert.equal(revokedA.status, 200);
    assert.deepEqual(revokedA.json().sessions.map((s) => s.id), [idB]);
    assert.equal((await env.remote("/api/next/library", { cookie: cookieA })).status, 401);
    assert.equal((await env.remote(dlPath, { cookie: `${cookieA}; ${grantA}` })).status, 401);
    assert.equal((await env.remote("/api/next/library", { cookie: cookieB })).status, 200);

    // Changing password revokes all remaining sessions (including B) and rejects old password.
    const prepB = await env.remote(dlPath, { method: "POST", cookie: cookieB });
    const grantB = cookiePair(prepB.headers["set-cookie"]);
    const changed = await env.desktop("/api/remote-access/config", {
        body: { action: "change_password", password: "rotated-password-2" },
    });
    assert.equal(changed.status, 200);
    assert.deepEqual(changed.json().sessions, []);
    assert.equal((await env.remote("/api/next/library", { cookie: cookieB })).status, 401);
    assert.equal((await env.remote(dlPath, { cookie: `${cookieB}; ${grantB}` })).status, 401);
    assert.equal((await env.remote("/api/remote-access/login", { method: "POST", body: { password: "initial-password-1" } })).status, 401);

    // New password works, and self sign-out clears cookie and revokes session.
    const loginC = await env.remote("/api/remote-access/login", { method: "POST", body: { password: "rotated-password-2" } });
    assert.equal(loginC.status, 200);
    const cookieC = cookiePair(loginC.headers["set-cookie"]);
    const logoutC = await env.remote("/api/remote-access/logout", { method: "POST", body: {}, cookie: cookieC });
    assert.equal(logoutC.status, 200);
    assert.match(String(logoutC.headers["set-cookie"]), /wgse_session=;.*Max-Age=0; HttpOnly; SameSite=Strict/);
    assert.equal((await env.remote("/api/next/library", { cookie: cookieC })).status, 401);

    // Turning remote access off revokes active sessions and removes password_hash from config.toml.
    const loginD = await env.remote("/api/remote-access/login", { method: "POST", body: { password: "rotated-password-2" } });
    const cookieD = cookiePair(loginD.headers["set-cookie"]);
    assert.equal((await env.remote("/api/next/library", { cookie: cookieD })).status, 200);

    const disabled = await env.desktop("/api/remote-access/config", { body: { action: "disable" } });
    assert.equal(disabled.status, 200);
    assert.deepEqual(disabled.json(), {
        enabled: false,
        hasPassword: false,
        sessions: [],
        remoteListening: false,
        remoteUrls: [],
    });

    const tomlAfterDisable = parseToml(await readFile(env.configFile, "utf8"));
    assert.equal(tomlAfterDisable.remote_access.enabled, false);
    assert.equal(tomlAfterDisable.remote_access.password_hash, undefined);
    assert.equal((await env.remote("/api/next/library", { cookie: cookieD })).status, 401);
    assert.equal((await env.remote("/next/", { cookie: cookieD })).status, 403);
    assert.equal((await env.remote("/api/remote-access/login", { method: "POST", body: { password: "rotated-password-2" } })).status, 403);
});

test("#2260: session expires after 30 days", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "thirty-day-password" } });
    const login = await env.remote("/api/remote-access/login", { method: "POST", body: { password: "thirty-day-password" } });
    const cookie = cookiePair(login.headers["set-cookie"]);

    env.advanceMs(29 * 24 * 60 * 60 * 1000);
    assert.equal((await env.remote("/api/next/library", { cookie })).status, 200);

    env.advanceMs(2 * 24 * 60 * 60 * 1000);
    assert.equal((await env.remote("/api/next/library", { cookie })).status, 401);
});

test("#2260: session store awaits single load promise so startup revokeAll cannot be undone by pending read", async (t) => {
    const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-session-race-"));
    t.after(() => rm(tempRoot, { force: true, recursive: true }));
    const storeFile = path.join(tempRoot, "remote-sessions.json");
    const fp = passwordFingerprint("scrypt$ln=15,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB");

    const writer = new RemoteAccessStore({ storePath: () => storeFile });
    const { cookieValue } = await writer.createSession(fp, "Mozilla/5.0 (iPhone) Safari/604.1");
    const cookieHeader = `wgse_session=${cookieValue}`;
    assert.equal((await writer.listSessions(fp)).length, 1);

    // Fresh store (simulating server startup): authenticate() starts reading disk while revokeAll() runs concurrently.
    const reader = new RemoteAccessStore({ storePath: () => storeFile });
    const [authResult] = await Promise.all([
        reader.authenticate(cookieHeader, fp),
        reader.revokeAll(),
    ]);
    // Regardless of whether auth read before revoke, once both settle the session MUST stay revoked on disk and in memory.
    assert.ok(authResult === undefined || typeof authResult.id === "string");
    assert.deepEqual(await reader.listSessions(fp), []);
    assert.equal(await reader.authenticate(cookieHeader, fp), undefined);
    assert.deepEqual(JSON.parse(await readFile(storeFile, "utf8")), []);
});

test("#2260: loopback reverse proxy with Forwarded / X-Forwarded-* headers is never trusted as desktop", async (t) => {
    const env = await setupServer(t);
    const loopbackHost = `127.0.0.1:${env.port}`;

    // Remote access OFF: forwarded traffic with loopback Host must be refused and never receive apiToken.
    for (const proxyHeaders of [
        { host: loopbackHost, "x-forwarded-proto": "https" },
        { host: loopbackHost, "x-forwarded-for": "192.0.2.50" },
        { host: loopbackHost, forwarded: "for=192.0.2.50;proto=https" },
    ]) {
        for (const target of ["/next/", "/classic/", "/viewer", "/api/remote-access/status"]) {
            const res = await rawRequest(env.baseURL, target, { headers: proxyHeaders });
            assert.equal(res.status, 403, `Expected 403 for proxied ${target} with ${JSON.stringify(proxyHeaders)}`);
            assert.ok(!res.text.includes(apiToken), `Desktop token leaked on proxied ${target}`);
        }
    }

    // Remote access ON: proxied loopback traffic goes through remote sign-in without desktop token.
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "proxy-test-password" } });

    for (const proxyHeaders of [
        { host: loopbackHost, "x-forwarded-proto": "https" },
        { host: loopbackHost, forwarded: "for=192.0.2.50;proto=https" },
    ]) {
        const nextPage = await rawRequest(env.baseURL, "/next/", { headers: proxyHeaders });
        assert.equal(nextPage.status, 200);
        assert.ok(!nextPage.text.includes(apiToken));
        assert.ok(nextPage.text.includes('<meta name="gfc-api-token" content="">'));
        assert.ok(nextPage.text.includes('<meta name="wgse-remote-access" content="1">'));

        const classicPage = await rawRequest(env.baseURL, "/classic/", { headers: proxyHeaders });
        assert.equal(classicPage.status, 403);
        assert.ok(!classicPage.text.includes(apiToken));

        const status = await rawRequest(env.baseURL, "/api/remote-access/status", { headers: proxyHeaders });
        assert.equal(status.status, 200);
        assert.equal(status.json().remote, true);
        assert.equal(status.json().authenticated, false);

        const adminAttempt = await rawRequest(env.baseURL, "/api/remote-access/config", {
            method: "POST",
            body: { action: "disable" },
            headers: {
                ...proxyHeaders,
                "content-type": "application/json",
                origin: `https://${loopbackHost}`,
                "x-gfc-token": apiToken,
            },
        });
        assert.ok(adminAttempt.status === 401 || adminAttempt.status === 403);

        const login = await rawRequest(env.baseURL, "/api/remote-access/login", {
            method: "POST",
            body: { password: "proxy-test-password" },
            headers: {
                ...proxyHeaders,
                "content-type": "application/json",
                origin: `https://${loopbackHost}`,
            },
        });
        assert.equal(login.status, 200);
        assert.match(String(login.headers["set-cookie"]), /; Secure$/);
    }
});

test("#2260: concurrent logins reserve rate-limit capacity synchronously for both per-IP and global limits", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "concurrent-password" } });

    // Per-IP concurrent limit: fire 9 simultaneous wrong-password logins from the same client (limit 5).
    const perIpResponses = await Promise.all(
        Array.from({ length: 9 }, () =>
            env.remote("/api/remote-access/login", { method: "POST", body: { password: "wrong-password" } }),
        ),
    );
    const perIp401 = perIpResponses.filter((r) => r.status === 401);
    const perIp429 = perIpResponses.filter((r) => r.status === 429);
    assert.equal(perIp401.length, 5, "At most 5 concurrent attempts per IP may reach password verification");
    assert.equal(perIp429.length, 4, "Remaining 4 concurrent attempts must be immediately rejected with 429");
    for (const limited of perIp429) {
        assert.equal(limited.json().code, "rate_limited");
        assert.ok(Number(limited.headers["retry-after"]) > 0);
    }

    // Global concurrent limit across distinct IPs: 4 IPs x 3 concurrent requests = 12 (per-IP max 5, global max 7).
    const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-global-limit-"));
    t.after(() => rm(tempRoot, { force: true, recursive: true }));
    const store = new RemoteAccessStore({
        storePath: () => path.join(tempRoot, "remote-sessions.json"),
        maxAttempts: 5,
        maxGlobalAttempts: 7,
    });
    const manifest = wgsManifest();
    const configFile = path.join(usersWorkspaceFor(tempRoot), "config.toml");
    await mkdir(path.dirname(configFile), { recursive: true });
    const handler = createRequestHandler({
        addDevReloadClient() {},
        apiToken,
        bundleRoot: tempRoot,
        distRoot: tempRoot,
        dynamicActions: new Map(),
        enableDevReload: false,
        hostnames: ["phone.test"],
        jobServer: undefined,
        localizedBundleLoader: { async load() { return { manifest, labels: {} }; } },
        async loadBundle() { return {}; },
        manifest,
        maxBodyBytes: 1_048_576,
        remoteAccessStore: store,
        repoRoot: path.resolve(".."),
        async runProcess() { return { exitCode: 0, stdout: "", stderr: "" }; },
        shutdown() {},
        sourceBundleRoot: tempRoot,
        webRoot: tempRoot,
    });

    const invokeHandler = async (remoteAddress, target, body, headers = {}) => {
        const { Readable } = await import("node:stream");
        const payload = JSON.stringify(body);
        const req = Readable.from([Buffer.from(payload)]);
        req.method = "POST";
        req.url = target;
        req.headers = {
            host: "phone.test:8788",
            origin: "http://phone.test:8788",
            "content-type": "application/json",
            "content-length": String(Buffer.byteLength(payload)),
            ...headers,
        };
        req.socket = { remoteAddress, localAddress: "127.0.0.1", localPort: 8788 };
        return new Promise((resolve) => {
            const resHeaders = {};
            const chunks = [];
            const res = {
                statusCode: 200,
                headersSent: false,
                writableEnded: false,
                destroyed: false,
                setHeader(k, v) { resHeaders[k.toLowerCase()] = v; },
                writeHead(code, hdrs = {}) {
                    this.statusCode = code;
                    this.headersSent = true;
                    for (const [k, v] of Object.entries(hdrs)) resHeaders[k.toLowerCase()] = v;
                    return this;
                },
                end(chunk) {
                    if (chunk) chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
                    this.writableEnded = true;
                    resolve({ status: this.statusCode, headers: resHeaders, text: Buffer.concat(chunks).toString("utf8") });
                },
            };
            void handler(req, res);
        });
    };

    const enableRes = await invokeHandler("127.0.0.1", "/api/remote-access/config",
        { action: "enable", password: "global-limit-password" },
        { host: "127.0.0.1:8788", origin: "http://127.0.0.1:8788", "x-gfc-token": apiToken });
    assert.equal(enableRes.status, 200);

    const clients = ["192.0.2.1", "192.0.2.2", "192.0.2.3", "192.0.2.4"];
    const globalResponses = await Promise.all(
        clients.flatMap((ip) =>
            Array.from({ length: 3 }, () => invokeHandler(ip, "/api/remote-access/login", { password: "wrong-password" })),
        ),
    );
    const global401 = globalResponses.filter((r) => r.status === 401);
    const global429 = globalResponses.filter((r) => r.status === 429);
    assert.equal(global401.length, 7, "At most 7 concurrent attempts globally may reach password verification");
    assert.equal(global429.length, 5, "Remaining 5 concurrent attempts must be rejected with 429");
    for (const limited of global429) {
        assert.equal(JSON.parse(limited.text).code, "rate_limited");
        assert.ok(Number(limited.headers["retry-after"]) > 0);
    }
});

test("#2260: remote listener starts on enable with scoped Host allow-list, honors server.remote_port, and stops on disable", async (t) => {
    // Pure address discovery ordering & filtering check.
    const discovered = buildRemoteAddresses({
        interfaces: {
            lo0: [{ address: "127.0.0.1", family: "IPv4", internal: true, netmask: "255.0.0.0", mac: "", cidr: null }],
            en0: [
                { address: "192.168.1.42", family: "IPv4", internal: false, netmask: "255.255.255.0", mac: "", cidr: null },
                { address: "169.254.1.2", family: "IPv4", internal: false, netmask: "255.255.0.0", mac: "", cidr: null },
                { address: "fe80::1", family: "IPv6", internal: false, netmask: "", mac: "", cidr: null, scopeid: 1 },
            ],
            utun3: [
                { address: "100.64.1.10", family: "IPv4", internal: false, netmask: "255.192.0.0", mac: "", cidr: null },
            ],
        },
        hostName: "studio-mac.local",
        tailscaleDnsNames: ["studio-mac.tail1234.ts.net."],
        tailscaleIps: ["100.64.1.10", "fd7a:115c:a1e0::1"],
        extraAllowedHosts: ["custom.example", "*.bad.example"],
    });
    assert.deepEqual(discovered.targets, [
        { host: "studio-mac.tail1234.ts.net", kind: "tailscale" },
        { host: "100.64.1.10", kind: "tailscale" },
        { host: "192.168.1.42", kind: "lan" },
        { host: "studio-mac.local", kind: "hostname" },
    ]);
    assert.ok(discovered.hostnames.includes("studio-mac.tail1234.ts.net"));
    assert.ok(discovered.hostnames.includes("192.168.1.42"));
    assert.ok(discovered.hostnames.includes("studio-mac.local"));
    assert.ok(discovered.hostnames.includes("[fd7a:115c:a1e0::1]"));
    assert.ok(discovered.hostnames.includes("custom.example"));
    assert.ok(!discovered.hostnames.includes("*.bad.example"));
    assert.ok(!discovered.hostnames.includes("169.254.1.2"));

    // Dual-listener integration test: desktop stays loopback-only, remote listener opens on enable & closes on disable.
    const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-remote-listener-"));
    for (const [key, value] of Object.entries(dataEnvironment(tempRoot))) {
        const original = process.env[key];
        process.env[key] = value;
        t.after(() => {
            if (original === undefined) delete process.env[key];
            else process.env[key] = original;
        });
    }
    t.after(() => rm(tempRoot, { force: true, recursive: true }));

    await mkdir(path.join(tempRoot, "next", "assets"), { recursive: true });
    await mkdir(path.join(tempRoot, "web"), { recursive: true });
    await writeFile(path.join(tempRoot, "index.html"), '<!doctype html><head><meta name="gfc-api-token" content=""></head><body>classic</body>\n');
    await cp(new URL("../../next/index.html", import.meta.url), path.join(tempRoot, "next", "index.html"));
    await mkdir(path.dirname(appSettingsPath()), { recursive: true });
    await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "deferred", ui: "next" }));

    const manifest = wgsManifest();
    let desktopPort = 0;
    let handleRequest;
    const remoteListener = createRemoteListener({
        getDesktopPort: () => desktopPort,
        handleRequest: (req, res) => handleRequest(req, res),
        discoverAddresses: async () => discovered,
    });
    t.after(() => remoteListener.stop());

    const context = {
        addDevReloadClient() {},
        apiToken,
        bundleRoot: tempRoot,
        distRoot: tempRoot,
        dynamicActions: new Map(),
        enableDevReload: false,
        hostnames: [],
        jobServer: undefined,
        localizedBundleLoader: { async load() { return { manifest, labels: {} }; } },
        async loadBundle() { return {}; },
        manifest,
        maxBodyBytes: 1_048_576,
        remoteListener,
        repoRoot: path.resolve(".."),
        async runProcess() { return { exitCode: 0, stdout: "", stderr: "" }; },
        shutdown() {},
        sourceBundleRoot: tempRoot,
        webRoot: tempRoot,
    };
    handleRequest = createRequestHandler(context);
    const desktopServer = createServer(handleRequest).listen(0, "127.0.0.1");
    await once(desktopServer, "listening");
    desktopPort = desktopServer.address().port;
    t.after(() => {
        desktopServer.closeAllConnections();
        return new Promise((resolve) => desktopServer.close(resolve));
    });
    const desktopBase = `http://127.0.0.1:${desktopPort}`;
    const configFile = path.join(usersWorkspaceFor(tempRoot), "config.toml");

    // Enable remote access: starts remote listener on a separate free port (next after desktopPort).
    const enableRes = await rawRequest(desktopBase, "/api/remote-access/config", {
        method: "POST",
        body: { action: "enable", password: "listener-test-password" },
        headers: { "x-gfc-token": apiToken, "content-type": "application/json" },
    });
    assert.equal(enableRes.status, 200);
    const enableData = enableRes.json();
    assert.equal(enableData.enabled, true);
    assert.equal(enableData.remoteListening, true);
    assert.ok(Number.isInteger(enableData.remotePort) && enableData.remotePort > 0 && enableData.remotePort !== desktopPort);
    assert.equal(enableData.remoteUrls[0].url, `http://studio-mac.tail1234.ts.net:${enableData.remotePort}/`);
    assert.equal(enableData.remoteUrls[0].kind, "tailscale");

    const remotePort = enableData.remotePort;
    const remoteBase = `http://127.0.0.1:${remotePort}`;

    // Remote listener accepts discovered machine/Tailscale Host headers and serves /next/ WITHOUT apiToken.
    for (const allowedHost of [
        `studio-mac.tail1234.ts.net:${remotePort}`,
        `192.168.1.42:${remotePort}`,
        `studio-mac.local:${remotePort}`,
    ]) {
        const res = await rawRequest(remoteBase, "/next/", { headers: { host: allowedHost } });
        assert.equal(res.status, 200, `Remote listener must accept Host: ${allowedHost}`);
        assert.ok(!res.text.includes(apiToken), "Remote listener must never embed apiToken");
        assert.ok(res.text.includes('<meta name="wgse-remote-access" content="1">'));
    }

    // Remote listener rejects unknown Host headers.
    const evilHost = await rawRequest(remoteBase, "/next/", { headers: { host: `evil.example:${remotePort}` } });
    assert.equal(evilHost.status, 403);
    assert.equal(evilHost.json().code, "bad_host");

    // Remote listener NEVER treats even loopback requests as desktop.
    const remoteLoopbackClassic = await rawRequest(remoteBase, "/classic/");
    assert.equal(remoteLoopbackClassic.status, 403);
    assert.ok(!remoteLoopbackClassic.text.includes(apiToken));
    const remoteLoopbackNext = await rawRequest(remoteBase, "/next/");
    assert.equal(remoteLoopbackNext.status, 200);
    assert.ok(!remoteLoopbackNext.text.includes(apiToken));
    const remoteTokenAdmin = await rawRequest(remoteBase, "/api/remote-access/config", {
        method: "POST",
        body: { action: "disable" },
        headers: { "x-gfc-token": apiToken, "content-type": "application/json" },
    });
    assert.equal(remoteTokenAdmin.status, 401);

    // Host allow-list scoping: desktop listener stays strictly loopback-only and REJECTS remote hostnames!
    for (const remoteOnlyHost of [
        `studio-mac.tail1234.ts.net:${desktopPort}`,
        `192.168.1.42:${desktopPort}`,
        `studio-mac.local:${desktopPort}`,
    ]) {
        const desktopBadHost = await rawRequest(desktopBase, "/next/", { headers: { host: remoteOnlyHost } });
        assert.equal(desktopBadHost.status, 403, `Desktop listener must reject non-loopback Host: ${remoteOnlyHost}`);
        assert.equal(desktopBadHost.json().code, "bad_host");
    }

    // Disabling remote access stops the remote listener.
    const disableRes = await rawRequest(desktopBase, "/api/remote-access/config", {
        method: "POST",
        body: { action: "disable" },
        headers: { "x-gfc-token": apiToken, "content-type": "application/json" },
    });
    assert.equal(disableRes.status, 200);
    assert.equal(disableRes.json().remoteListening, false);
    assert.deepEqual(disableRes.json().remoteUrls, []);
    await assert.rejects(() => rawRequest(remoteBase, "/next/"), /ECONNREFUSED|ECONNRESET/);

    // Configured server.remote_port = desktopPort fails cleanly and rolls back config.toml.
    await mkdir(path.dirname(configFile), { recursive: true });
    await writeFile(configFile, `[server]\nremote_port = ${desktopPort}\n`);
    const conflictRes = await rawRequest(desktopBase, "/api/remote-access/config", {
        method: "POST",
        body: { action: "enable", password: "listener-test-password" },
        headers: { "x-gfc-token": apiToken, "content-type": "application/json" },
    });
    assert.equal(conflictRes.status, 409);
    assert.equal(conflictRes.json().code, "remote_port_conflict");
    const rolledBack = parseToml(await readFile(configFile, "utf8"));
    assert.equal(rolledBack.remote_access.enabled, false);

    // Configured free server.remote_port is honored exactly.
    const probe = createServer().listen(0, "127.0.0.1");
    await once(probe, "listening");
    const chosenPort = probe.address().port;
    await new Promise((resolve) => probe.close(resolve));
    await writeFile(configFile, `[server]\nremote_port = ${chosenPort}\n`);
    const customPortRes = await rawRequest(desktopBase, "/api/remote-access/config", {
        method: "POST",
        body: { action: "enable", password: "listener-test-password" },
        headers: { "x-gfc-token": apiToken, "content-type": "application/json" },
    });
    assert.equal(customPortRes.status, 200);
    assert.equal(customPortRes.json().remotePort, chosenPort);
    const customNext = await rawRequest(`http://127.0.0.1:${chosenPort}`, "/next/", {
        headers: { host: `192.168.1.42:${chosenPort}` },
    });
    assert.equal(customNext.status, 200);
    assert.ok(!customNext.text.includes(apiToken));

    // Wildcard main launch (--host 0.0.0.0 / ::) also allows discovered machine hosts for non-desktop traffic
    // when remote access is enabled, while still rejecting unknown Host headers and never leaking apiToken.
    context.wildcardHost = true;
    const wildcardOk = await rawRequest(desktopBase, "/next/", {
        headers: { host: `192.168.1.42:${desktopPort}` },
    });
    assert.equal(wildcardOk.status, 200);
    assert.ok(!wildcardOk.text.includes(apiToken));
    const wildcardEvil = await rawRequest(desktopBase, "/next/", {
        headers: { host: `evil.example:${desktopPort}` },
    });
    assert.equal(wildcardEvil.status, 403);
    assert.equal(wildcardEvil.json().code, "bad_host");
    context.wildcardHost = false;
});

function openRemoteStream(baseURL, remoteHost, target, cookie, { pauseAfterFirstChunk = false } = {}) {
    return new Promise((resolve, reject) => {
        const chunks = [];
        let settled = false;
        let closedResolve;
        const closed = new Promise((res) => { closedResolve = res; });
        const req = httpRequest(baseURL, {
            path: target,
            method: "GET",
            headers: { host: remoteHost, cookie },
        }, (response) => {
            if (response.statusCode !== 200) {
                reject(new Error(`Expected 200 for ${target}, got ${response.statusCode}`));
                response.resume();
                return;
            }
            let closedFlag = false;
            const markClosed = () => {
                if (closedFlag) return;
                closedFlag = true;
                closedResolve();
            };
            response.on("close", markClosed);
            response.on("aborted", markClosed);
            response.on("end", markClosed);
            response.on("error", markClosed);
            response.socket?.on("close", markClosed);
            response.on("data", (chunk) => {
                chunks.push(chunk);
                if (!settled) {
                    settled = true;
                    if (pauseAfterFirstChunk) response.pause();
                    resolve({
                        response,
                        closed,
                        isClosed: () => closedFlag,
                        text: () => Buffer.concat(chunks).toString("utf8"),
                        bytes: () => Buffer.concat(chunks).length,
                        waitForMatch(pattern, timeoutMs = 2000) {
                            if (pattern.test(Buffer.concat(chunks).toString("utf8"))) return Promise.resolve();
                            return new Promise((res, rej) => {
                                const timer = setTimeout(() => {
                                    response.off("data", onData);
                                    rej(new Error(`Timed out waiting for ${pattern}`));
                                }, timeoutMs);
                                const onData = () => {
                                    if (pattern.test(Buffer.concat(chunks).toString("utf8"))) {
                                        clearTimeout(timer);
                                        response.off("data", onData);
                                        res();
                                    }
                                };
                                response.on("data", onData);
                            });
                        },
                        close() {
                            req.destroy();
                            response.destroy();
                        },
                    });
                }
            });
        });
        req.on("error", (error) => {
            if (!settled) reject(error);
            else closedResolve();
        });
        req.end();
    });
}

async function waitClosed(stream, label, timeoutMs = 2000) {
    let timer;
    try {
        await Promise.race([
            stream.closed,
            new Promise((_, reject) => {
                timer = setTimeout(() => reject(new Error(`Timed out waiting for ${label} stream to close`)), timeoutMs);
            }),
        ]);
    } finally {
        clearTimeout(timer);
    }
}

test("#2260/#2273: open remote job-event streams and downloads are destroyed on revokeSession, revokeAll, password change, logout, expiry, and disable", async (t) => {
    const env = await setupServer(t, { expiryCheckIntervalMs: 20 });
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "stream-password-1" } });

    const signIn = async (password, ua) => {
        const res = await env.remote("/api/remote-access/login", {
            method: "POST",
            body: { password },
            headers: { "user-agent": ua },
        });
        assert.equal(res.status, 200);
        return { id: res.json().session.id, cookie: cookiePair(res.headers["set-cookie"]) };
    };

    const largeDlPath = `/api/next/files/library/${env.largeLibraryId}/download`;
    const openPausedDownload = async (cookie) => {
        const prep = await env.remote(largeDlPath, { method: "POST", cookie });
        assert.equal(prep.status, 200);
        const grant = cookiePair(prep.headers["set-cookie"]);
        return openRemoteStream(env.baseURL, env.remoteHost, largeDlPath, `${cookie}; ${grant}`, {
            pauseAfterFirstChunk: true,
        });
    };

    // 1. revokeSession destroys session A's open SSE stream & paused download, while leaving session B's stream alive.
    const sessA = await signIn("stream-password-1", "Mozilla/5.0 (iPhone) Safari/604.1");
    const sessB = await signIn("stream-password-1", "Mozilla/5.0 (Android 15) Chrome/130.0.0.0");
    const sseA = await openRemoteStream(env.baseURL, env.remoteHost, "/api/next/jobs/qc1/events", sessA.cookie);
    const dlA = await openPausedDownload(sessA.cookie);
    const sseB = await openRemoteStream(env.baseURL, env.remoteHost, "/api/next/jobs/qc1/events", sessB.cookie);
    t.after(() => { sseA.close(); dlA.close(); sseB.close(); });
    assert.match(sseA.text(), /"running"/);
    assert.match(sseB.text(), /"running"/);
    assert.ok(dlA.bytes() > 0 && dlA.bytes() < 4 * 1024 * 1024);

    const revokeA = await env.desktop("/api/remote-access/sessions/revoke", { body: { id: sessA.id } });
    assert.equal(revokeA.status, 200);
    await waitClosed(sseA, "session A SSE after revokeSession");
    dlA.response.resume();
    await waitClosed(dlA, "session A download after revokeSession");
    assert.equal(dlA.response.complete, false, "Revoked download must abort before completing");
    assert.ok(dlA.bytes() < 32 * 1024 * 1024, "Revoked download must stop transferring remaining bytes");

    // Push a new event: B must receive it, A must not.
    env.pushJobEvent(2, "after-revoke-A");
    await sseB.waitForMatch(/after-revoke-A/);
    assert.ok(!sseA.text().includes("after-revoke-A"));

    // 2. Password change destroys remaining open SSE stream (session B).
    const changed = await env.desktop("/api/remote-access/config", {
        body: { action: "change_password", password: "stream-password-2" },
    });
    assert.equal(changed.status, 200);
    await waitClosed(sseB, "session B SSE after password change");
    env.pushJobEvent(3, "after-password-change");
    assert.ok(!sseB.text().includes("after-password-change"));

    // 3. revokeAll destroys open SSE stream (session C).
    const sessC = await signIn("stream-password-2", "Mozilla/5.0 (iPad) Safari/604.1");
    const sseC = await openRemoteStream(env.baseURL, env.remoteHost, "/api/next/jobs/qc1/events", sessC.cookie);
    t.after(() => sseC.close());
    assert.equal((await env.desktop("/api/remote-access/sessions/revoke", { body: { all: true } })).status, 200);
    await waitClosed(sseC, "session C SSE after revokeAll");

    // 4. Self-logout succeeds with 200 + clearing Set-Cookie AND destroys the session's open SSE stream.
    const sessD = await signIn("stream-password-2", "Mozilla/5.0 (Linux) Firefox/130.0");
    const sseD = await openRemoteStream(env.baseURL, env.remoteHost, "/api/next/jobs/qc1/events", sessD.cookie);
    t.after(() => sseD.close());
    const logoutD = await env.remote("/api/remote-access/logout", { method: "POST", body: {}, cookie: sessD.cookie });
    assert.equal(logoutD.status, 200);
    assert.match(String(logoutD.headers["set-cookie"]), /Max-Age=0/);
    await waitClosed(sseD, "session D SSE after self-logout");

    // 5. Expiry destroys open SSE stream & download automatically without any follow-up HTTP request.
    const sessE = await signIn("stream-password-2", "Mozilla/5.0 (Macintosh) Safari/605.1");
    const sseE = await openRemoteStream(env.baseURL, env.remoteHost, "/api/next/jobs/qc1/events", sessE.cookie);
    const dlE = await openPausedDownload(sessE.cookie);
    t.after(() => { sseE.close(); dlE.close(); });
    env.advanceMs(31 * 24 * 60 * 60 * 1000);
    await waitClosed(sseE, "session E SSE after expiry");
    dlE.response.resume();
    await waitClosed(dlE, "session E download after expiry");
    assert.equal(dlE.response.complete, false, "Expired download must abort before completing");
    assert.ok(dlE.bytes() < 32 * 1024 * 1024, "Expired download must stop transferring remaining bytes");

    // 6. Disable destroys open SSE stream & download.
    const sessF = await signIn("stream-password-2", "Mozilla/5.0 (Windows) Edge/130.0");
    const sseF = await openRemoteStream(env.baseURL, env.remoteHost, "/api/next/jobs/qc1/events", sessF.cookie);
    const dlF = await openPausedDownload(sessF.cookie);
    t.after(() => { sseF.close(); dlF.close(); });
    const disabled = await env.desktop("/api/remote-access/config", { body: { action: "disable" } });
    assert.equal(disabled.status, 200);
    await waitClosed(sseF, "session F SSE after disable");
    dlF.response.resume();
    await waitClosed(dlF, "session F download after disable");
    assert.equal(dlF.response.complete, false, "Disabled download must abort before completing");
    assert.ok(dlF.bytes() < 32 * 1024 * 1024, "Disabled download must stop transferring remaining bytes");
});

test("#2260: delayed password change overlapping disable is serialized and never re-enables remote access or listener", async (t) => {
    let pauseNextHash = false;
    let hashStartedResolve;
    let releaseHashResolve;
    const resetHashGate = () => {
        const hashStarted = new Promise((resolve) => { hashStartedResolve = resolve; });
        const releaseHash = new Promise((resolve) => { releaseHashResolve = resolve; });
        return { hashStarted, releaseHash };
    };
    let gate = resetHashGate();

    let desktopPort = 0;
    let handleRequest;
    const remoteListener = createRemoteListener({
        getDesktopPort: () => desktopPort,
        handleRequest: (req, res) => handleRequest(req, res),
        discoverAddresses: async () => ({
            hostnames: ["192.168.1.42"],
            targets: [{ host: "192.168.1.42", kind: "lan" }],
        }),
    });
    t.after(() => remoteListener.stop());

    const env = await setupServer(t, {
        remoteListener,
        remoteAccessCrypto: {
            async hashPassword(password) {
                if (pauseNextHash) {
                    pauseNextHash = false;
                    hashStartedResolve();
                    await gate.releaseHash;
                }
                return hashRemotePassword(password);
            },
        },
    });
    desktopPort = env.port;
    handleRequest = env.handler;

    const enableRes = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "initial-password-1" },
    });
    assert.equal(enableRes.status, 200);
    assert.equal(enableRes.json().remoteListening, true);
    const remotePort = enableRes.json().remotePort;

    // Overlap 1: slow change_password starts hashing; disable arrives before hashing completes.
    pauseNextHash = true;
    const changePromise = env.desktop("/api/remote-access/config", {
        body: { action: "change_password", password: "slow-rotated-password-2" },
    });
    await gate.hashStarted;

    let disableFinishedEarly = false;
    const disablePromise = env.desktop("/api/remote-access/config", {
        body: { action: "disable" },
    }).then((res) => {
        disableFinishedEarly = true;
        return res;
    });

    await new Promise((resolve) => setTimeout(resolve, 40));
    assert.equal(disableFinishedEarly, false, "Disable must wait for the in-flight transition mutex");

    releaseHashResolve();
    const [changeRes, disableRes] = await Promise.all([changePromise, disablePromise]);
    assert.equal(changeRes.status, 200);
    assert.equal(disableRes.status, 200);
    assert.equal(disableRes.json().enabled, false);
    assert.equal(disableRes.json().remoteListening, false);

    // Final disk & listener state must stay disabled (change_password must NEVER overwrite disable).
    const tomlAfter = parseToml(await readFile(env.configFile, "utf8"));
    assert.equal(tomlAfter.remote_access.enabled, false);
    assert.equal(tomlAfter.remote_access.password_hash, undefined);
    const statusAfter = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.equal(statusAfter.enabled, false);
    assert.equal(statusAfter.remoteListening, false);
    await assert.rejects(() => rawRequest(`http://127.0.0.1:${remotePort}`, "/next/"), /ECONNREFUSED|ECONNRESET/);

    // Overlap 2: disable starts first (holding mutex through listener stop); concurrent change_password runs after and fails 409.
    const reEnable = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "re-enabled-password-3" },
    });
    assert.equal(reEnable.status, 200);
    const origSync = remoteListener.sync.bind(remoteListener);
    let stopStartedResolve;
    let releaseStopResolve;
    const stopStarted = new Promise((resolve) => { stopStartedResolve = resolve; });
    const releaseStop = new Promise((resolve) => { releaseStopResolve = resolve; });
    let interceptStop = true;
    remoteListener.sync = async (opts) => {
        if (!opts.enabled && interceptStop) {
            interceptStop = false;
            stopStartedResolve();
            await releaseStop;
        }
        return origSync(opts);
    };
    const disable2Promise = env.desktop("/api/remote-access/config", { body: { action: "disable" } });
    await stopStarted;
    const changeAfterDisablePromise = env.desktop("/api/remote-access/config", {
        body: { action: "change_password", password: "late-change-password-4" },
    });
    releaseStopResolve();
    const [disable2Res, changeAfterDisableRes] = await Promise.all([disable2Promise, changeAfterDisablePromise]);
    assert.equal(disable2Res.status, 200);
    assert.equal(changeAfterDisableRes.status, 409);
    assert.equal(changeAfterDisableRes.json().code, "remote_access_disabled");
    const tomlFinal = parseToml(await readFile(env.configFile, "utf8"));
    assert.equal(tomlFinal.remote_access.enabled, false);
    assert.equal((await env.desktop("/api/remote-access/status", { method: "GET" })).json().remoteListening, false);
});

test("#2260: delayed old-password login across rotation fails without pruning new-password sessions", async (t) => {
    let pausePassword;
    let verifyStartedResolve;
    let releaseVerifyResolve;
    const resetVerifyGate = (targetPassword) => {
        pausePassword = targetPassword;
        const started = new Promise((resolve) => { verifyStartedResolve = resolve; });
        const release = new Promise((resolve) => { releaseVerifyResolve = resolve; });
        return { started, release };
    };
    let gate = resetVerifyGate("old-password-1");

    const env = await setupServer(t, {
        remoteAccessCrypto: {
            async verifyPassword(password, storedHash) {
                const ok = await verifyRemotePassword(password, storedHash);
                if (password === pausePassword) {
                    pausePassword = undefined;
                    verifyStartedResolve();
                    await gate.release;
                }
                return ok;
            },
        },
    });

    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "old-password-1" } });

    // Client 1 starts signing in with the old password and pauses after scrypt verification.
    const staleLoginPromise = env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "old-password-1" },
    });
    await gate.started;

    // Desktop rotates the password, then Client 2 signs in successfully with the new password.
    const rotateRes = await env.desktop("/api/remote-access/config", {
        body: { action: "change_password", password: "new-password-2" },
    });
    assert.equal(rotateRes.status, 200);

    const newLoginRes = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "new-password-2" },
        headers: { "user-agent": "Mozilla/5.0 (iPhone) Safari/604.1" },
    });
    assert.equal(newLoginRes.status, 200);
    const newCookie = cookiePair(newLoginRes.headers["set-cookie"]);
    const newSessionId = newLoginRes.json().session.id;
    assert.equal((await env.remote("/api/next/library", { cookie: newCookie })).status, 200);

    // Release Client 1's stale verification: it MUST fail 401 without issuing a cookie or pruning Client 2's session.
    releaseVerifyResolve();
    const staleLoginRes = await staleLoginPromise;
    assert.equal(staleLoginRes.status, 401);
    assert.equal(staleLoginRes.json().code, "invalid_password");
    assert.equal(staleLoginRes.headers["set-cookie"], undefined);

    // Client 2's session must still be active and untouched.
    assert.equal((await env.remote("/api/next/library", { cookie: newCookie })).status, 200);
    const desktopStatus = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.deepEqual(desktopStatus.sessions.map((s) => s.id), [newSessionId]);

    // Also test delayed login overlapping disable: must fail 403 without creating a session.
    gate = resetVerifyGate("new-password-2");
    const loginBeforeDisable = env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "new-password-2" },
    });
    await gate.started;
    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "disable" } })).status, 200);
    releaseVerifyResolve();
    const lateDisableLogin = await loginBeforeDisable;
    assert.equal(lateDisableLogin.status, 403);
    assert.equal(lateDisableLogin.json().code, "remote_access_disabled");
    assert.equal(lateDisableLogin.headers["set-cookie"], undefined);
});

test("#2260: remote-access config holds workspace-use lease and rejects stale bundle/settings target across workspace moves", async (t) => {
    // Part A: An active workspace move blocks enabling remote access with 409 workspaceMoveInProgress.
    let moveStartedResolve;
    let releaseMoveResolve;
    const moveStarted = new Promise((resolve) => { moveStartedResolve = resolve; });
    const releaseMove = new Promise((resolve) => { releaseMoveResolve = resolve; });

    let desktopPort = 0;
    let handleRequest;
    const remoteListener = createRemoteListener({
        getDesktopPort: () => desktopPort,
        handleRequest: (req, res) => handleRequest(req, res),
        discoverAddresses: async () => ({
            hostnames: ["192.168.1.42"],
            targets: [{ host: "192.168.1.42", kind: "lan" }],
        }),
    });
    t.after(() => remoteListener.stop());

    let pauseNextHash = false;
    let hashStartedResolve;
    let releaseHashResolve;
    const resetHashGate = () => {
        const started = new Promise((resolve) => { hashStartedResolve = resolve; });
        const release = new Promise((resolve) => { releaseHashResolve = resolve; });
        return { started, release };
    };
    let hashGate = resetHashGate();

    let blockMove = true;
    const env = await setupServer(t, {
        remoteListener,
        async moveWorkspace() {
            if (blockMove) {
                moveStartedResolve();
                await releaseMove;
            }
        },
        remoteAccessCrypto: {
            async hashPassword(password) {
                if (pauseNextHash) {
                    pauseNextHash = false;
                    hashStartedResolve();
                    await hashGate.release;
                }
                return hashRemotePassword(password);
            },
        },
    });
    desktopPort = env.port;
    handleRequest = env.handler;

    const movePromise = env.desktop("/api/workspace-location/move", { body: { folder: "/elsewhere" } });
    await moveStarted;

    const blockedEnable = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "during-move-password" },
    });
    assert.equal(blockedEnable.status, 409);
    assert.equal(blockedEnable.json().error, "workspaceMoveInProgress");
    await assert.rejects(() => readFile(env.configFile, "utf8"), /ENOENT/);
    assert.equal((await env.desktop("/api/remote-access/status", { method: "GET" })).json().remoteListening, false);

    releaseMoveResolve();
    const moveText = (await movePromise).text;
    assert.match(moveText, /"type":"complete"/);
    blockMove = false;

    // Part B: While enable is hashing, it holds a workspace-use lease that rejects a concurrent workspace move.
    pauseNextHash = true;
    const enablePromise = env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "holds-lease-password" },
    });
    await hashGate.started;

    const blockedMove = await env.desktop("/api/workspace-location/move", { body: { folder: "/elsewhere" } });
    assert.match(blockedMove.text, /"type":"error".*"workspaceMoveBusy"/);

    releaseHashResolve();
    assert.equal((await enablePromise).status, 200);
    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "disable" } })).status, 200);

    // Part C: If the workspace / settings target relocates mid-hash (e.g. another window moved it),
    // enable rejects with 409 without recreating the old config.toml or starting the listener.
    const oldUsersDir = path.join(env.tempRoot, "old-users-workspace");
    const newUsersDir = path.join(env.tempRoot, "new-users-workspace");
    await mkdir(oldUsersDir, { recursive: true });
    await mkdir(newUsersDir, { recursive: true });
    registerUsersWorkspace(env.context.bundleRoot, oldUsersDir, false);
    const oldConfigFile = path.join(oldUsersDir, "config.toml");

    hashGate = resetHashGate();
    pauseNextHash = true;
    const staleEnablePromise = env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "stale-workspace-password" },
    });
    await hashGate.started;

    // Simulate the workspace moving to newUsersDir and removing the old folder while hashing is in flight.
    await rm(oldUsersDir, { recursive: true, force: true });
    registerUsersWorkspace(env.context.bundleRoot, newUsersDir, false);
    await recordWorkspaceMove(env.context.manifest, newUsersDir);

    releaseHashResolve();
    const staleEnableRes = await staleEnablePromise;
    assert.equal(staleEnableRes.status, 409);
    await assert.rejects(() => readFile(oldConfigFile, "utf8"), /ENOENT/, "Old config.toml must not be recreated");
    await assert.rejects(() => readFile(path.join(newUsersDir, "config.toml"), "utf8"), /ENOENT/);
    assert.equal((await env.desktop("/api/remote-access/status", { method: "GET" })).json().remoteListening, false);
});

test("#2260: disable stops remote listener even when revokeAll persistence fails", async (t) => {
    let desktopPort = 0;
    let handleRequest;
    const remoteListener = createRemoteListener({
        getDesktopPort: () => desktopPort,
        handleRequest: (req, res) => handleRequest(req, res),
        discoverAddresses: async () => ({
            hostnames: ["192.168.1.42"],
            targets: [{ host: "192.168.1.42", kind: "lan" }],
        }),
    });
    t.after(() => remoteListener.stop());
    const env = await setupServer(t, { remoteListener });
    desktopPort = env.port;
    handleRequest = env.handler;

    const enableRes = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "disable-fail-password" },
    });
    assert.equal(enableRes.status, 200);
    const remotePort = enableRes.json().remotePort;
    assert.equal(enableRes.json().remoteListening, true);

    const loginRes = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "disable-fail-password" },
    });
    assert.equal(loginRes.status, 200);
    const sse = await openRemoteStream(
        env.baseURL,
        env.remoteHost,
        "/api/next/jobs/qc1/events",
        cookiePair(loginRes.headers["set-cookie"]),
    );
    t.after(() => sse.close());

    const origRevokeAll = env.remoteAccessStore.revokeAll.bind(env.remoteAccessStore);
    let failOnce = true;
    env.remoteAccessStore.revokeAll = async () => {
        if (failOnce) {
            failOnce = false;
            throw new Error("simulated session-revocation persist failure");
        }
        return origRevokeAll();
    };

    const disableRes = await env.desktop("/api/remote-access/config", { body: { action: "disable" } });
    assert.equal(disableRes.status, 500);

    // Config is disabled, active stream is closed, and the all-interfaces listener is already stopped.
    const tomlAfter = parseToml(await readFile(env.configFile, "utf8"));
    assert.equal(tomlAfter.remote_access.enabled, false);
    await waitClosed(sse, "SSE stream during disable with failed revokeAll");
    const statusAfter = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.equal(statusAfter.enabled, false);
    assert.equal(statusAfter.remoteListening, false);
    await assert.rejects(() => rawRequest(`http://127.0.0.1:${remotePort}`, "/next/"), /ECONNREFUSED|ECONNRESET/);
});

test("#2260: enable and change_password roll back listener state alongside config when a later step fails", async (t) => {
    let desktopPort = 0;
    let handleRequest;
    const remoteListener = createRemoteListener({
        getDesktopPort: () => desktopPort,
        handleRequest: (req, res) => handleRequest(req, res),
        discoverAddresses: async () => ({
            hostnames: ["192.168.1.42"],
            targets: [{ host: "192.168.1.42", kind: "lan" }],
        }),
    });
    t.after(() => remoteListener.stop());
    const env = await setupServer(t, { remoteListener });
    desktopPort = env.port;
    handleRequest = env.handler;

    const origSync = remoteListener.sync.bind(remoteListener);
    const syncCalls = [];
    let lastStartedPort;
    remoteListener.sync = async (opts) => {
        syncCalls.push(opts);
        const status = await origSync(opts);
        if (opts.enabled && status.port) lastStartedPort = status.port;
        return status;
    };

    const origRevokeAll = env.remoteAccessStore.revokeAll.bind(env.remoteAccessStore);
    let failRevokeCount = 1;
    env.remoteAccessStore.revokeAll = async () => {
        if (failRevokeCount > 0) {
            failRevokeCount -= 1;
            throw new Error("simulated revokeAll failure");
        }
        return origRevokeAll();
    };

    // Case 1: initial enable fails in revokeAll after listener started -> rolls back config AND stops listener.
    const failedInitial = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "initial-rollback-pw" },
    });
    assert.equal(failedInitial.status, 500);
    assert.ok(lastStartedPort > 0, "Listener should have started before revokeAll failed");
    assert.deepEqual(syncCalls.map((c) => c.enabled), [true, false]);
    const tomlInitial = parseToml(await readFile(env.configFile, "utf8"));
    assert.equal(tomlInitial.remote_access.enabled, false);
    assert.equal(tomlInitial.remote_access.password_hash, undefined);
    const statusInitial = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.equal(statusInitial.enabled, false);
    assert.equal(statusInitial.remoteListening, false);
    await assert.rejects(() => rawRequest(`http://127.0.0.1:${lastStartedPort}`, "/next/"), /ECONNREFUSED|ECONNRESET/);

    // Case 2: enable succeeds with allowed_hosts, then change_password & re-enable fail in revokeAll
    // -> rolls back config AND restores previous enabled listener configuration.
    await writeFile(env.configFile, '[server]\nallowed_hosts = ["kept.example"]\n');
    const enabledRes = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "working-password-1" },
    });
    assert.equal(enabledRes.status, 200);
    const activePort = enabledRes.json().remotePort;
    const previousHash = parseToml(await readFile(env.configFile, "utf8")).remote_access.password_hash;

    for (const action of ["change_password", "enable"]) {
        syncCalls.length = 0;
        failRevokeCount = 1;
        const failedUpdate = await env.desktop("/api/remote-access/config", {
            body: { action, password: `failed-${action}-password` },
        });
        assert.equal(failedUpdate.status, 500);
        assert.deepEqual(
            syncCalls.map((c) => ({ enabled: c.enabled, extraAllowedHosts: c.extraAllowedHosts })),
            [
                { enabled: true, extraAllowedHosts: ["kept.example"] },
                { enabled: true, extraAllowedHosts: ["kept.example"] },
            ],
        );
        const tomlRestored = parseToml(await readFile(env.configFile, "utf8"));
        assert.equal(tomlRestored.remote_access.enabled, true);
        assert.equal(tomlRestored.remote_access.password_hash, previousHash);
        const statusRestored = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
        assert.equal(statusRestored.remoteListening, true);
        assert.equal(statusRestored.remotePort, activePort);
        assert.equal(
            (await env.remote("/api/remote-access/login", { method: "POST", body: { password: "working-password-1" } })).status,
            200,
        );
        assert.equal(
            (await env.remote("/api/remote-access/login", { method: "POST", body: { password: `failed-${action}-password` } })).status,
            401,
        );
    }
});

test("#2260: stale status session listing filters non-destructively without pruning new-password sessions or streams", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "old-status-password" } });

    const origListSessions = env.remoteAccessStore.listSessions.bind(env.remoteAccessStore);
    let pauseFirstList = true;
    let listStartedResolve;
    let releaseListResolve;
    const listStarted = new Promise((resolve) => { listStartedResolve = resolve; });
    const releaseList = new Promise((resolve) => { releaseListResolve = resolve; });
    env.remoteAccessStore.listSessions = async (fingerprint) => {
        if (pauseFirstList) {
            pauseFirstList = false;
            listStartedResolve();
            await releaseList;
        }
        return origListSessions(fingerprint);
    };

    // Status request captures old-status-password's fingerprint in routes.ts before pausing in listSessions.
    const staleStatusPromise = env.desktop("/api/remote-access/status", { method: "GET" });
    await listStarted;

    // Rotate password, sign in with the new password, and open an active SSE stream.
    assert.equal(
        (await env.desktop("/api/remote-access/config", {
            body: { action: "change_password", password: "new-status-password" },
        })).status,
        200,
    );
    const newLogin = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "new-status-password" },
        headers: { "user-agent": "Mozilla/5.0 (iPhone) Safari/604.1" },
    });
    assert.equal(newLogin.status, 200);
    const newSessionId = newLogin.json().session.id;
    const newCookie = cookiePair(newLogin.headers["set-cookie"]);
    const sse = await openRemoteStream(env.baseURL, env.remoteHost, "/api/next/jobs/qc1/events", newCookie);
    t.after(() => sse.close());

    // Resume the stale status listing with the old fingerprint: it must return [] without deleting the new session or stream.
    releaseListResolve();
    const staleStatusRes = await staleStatusPromise;
    assert.equal(staleStatusRes.status, 200);
    assert.deepEqual(staleStatusRes.json().sessions, []);

    env.pushJobEvent(42, "survived-stale-status");
    await sse.waitForMatch(/survived-stale-status/);
    assert.equal(sse.isClosed(), false);
    assert.equal((await env.remote("/api/next/library", { cookie: newCookie })).status, 200);

    const freshStatus = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.deepEqual(freshStatus.sessions.map((s) => s.id), [newSessionId]);
    const persisted = JSON.parse(await readFile(path.join(env.tempRoot, "remote-sessions.json"), "utf8"));
    assert.deepEqual(persisted.map((s) => s.id), [newSessionId]);
});

test(
    "#2260: enabling remote access or changing password restricts config.toml to 0600 on POSIX",
    { skip: process.platform === "win32" },
    async (t) => {
        const env = await setupServer(t);
        await mkdir(path.dirname(env.configFile), { recursive: true });
        await writeFile(env.configFile, "keep_awake = false\n", { mode: 0o644 });
        await chmod(env.configFile, 0o644);
        assert.equal((await stat(env.configFile)).mode & 0o777, 0o644);

        const enableRes = await env.desktop("/api/remote-access/config", {
            body: { action: "enable", password: "owner-only-password-1" },
        });
        assert.equal(enableRes.status, 200);
        assert.equal((await stat(env.configFile)).mode & 0o777, 0o600);

        // Changing password also tightens a group/world-readable config.toml back to 0600.
        await chmod(env.configFile, 0o644);
        assert.equal((await stat(env.configFile)).mode & 0o777, 0o644);
        const changeRes = await env.desktop("/api/remote-access/config", {
            body: { action: "change_password", password: "owner-only-password-2" },
        });
        assert.equal(changeRes.status, 200);
        assert.equal((await stat(env.configFile)).mode & 0o777, 0o600);

        // Creating a fresh config.toml from scratch when enabling also produces 0600.
        await rm(env.configFile, { force: true });
        const freshRes = await env.desktop("/api/remote-access/config", {
            body: { action: "enable", password: "owner-only-password-3" },
        });
        assert.equal(freshRes.status, 200);
        assert.equal((await stat(env.configFile)).mode & 0o777, 0o600);
    },
);

test("#2269: remote session gets 403 on all Library cluster mutating/local routes while read-only photo and online-only checks hold", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "library-cluster-secret" } });
    const login = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "library-cluster-secret" },
        headers: { "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1" },
    });
    assert.equal(login.status, 200);
    const cookie = cookiePair(login.headers["set-cookie"]);
    const person = `/v1/library/people/${env.personId}`;
    const fileHex = "c".repeat(64);
    const version = "d".repeat(64);

    // Every new/mutating/local-only Library cluster route must refuse a signed-in remote session with 403
    // and must never reach the upstream local CLI job server.
    env.upstreamRequests.length = 0;
    const refusedRoutes = [
        // Photo upload / delete / local read routes
        ["POST", `${person}/photo`, env.photoPng, { "content-type": "image/png" }],
        ["POST", `${person}/photo`, { bad: true }, { "content-type": "application/json" }],
        ["DELETE", `${person}/photo`, undefined, {}],
        ["GET", `${person}/photo`, undefined, {}],
        ["HEAD", `${person}/photo`, undefined, {}],
        ["POST", `/api/next/people/${env.personId}/photo`, env.photoPng, { "content-type": "image/png" }],
        ["POST", `/api/next/people/${env.personId}/photo`, {}, { "content-type": "application/json" }],
        ["DELETE", `/api/next/people/${env.personId}/photo`, undefined, {}],
        // Person creation, metadata edits, primary alignment, removal & removable-outputs preview
        ["POST", "/v1/library/people", { version, name: "New person", relationship: "Sister", note: "" }, {}],
        ["POST", person, { version, name: "Edited", note: "note", first_tested: "2021" }, {}],
        ["POST", `${person}/remove`, { version, confirmed: true, delete_outputs: true }, {}],
        ["POST", `${person}/primary`, { version, file_id: fileHex }, {}],
        ["GET", `${person}/removable-outputs`, undefined, {}],
        // File visibility (single & batch) and origin metadata edits
        ["POST", `/v1/library/files/${fileHex}/visibility`, { version, confirmed: true, listed: false }, {}],
        ["POST", "/v1/library/files/visibility", { version, confirmed: true, listed: false, file_ids: [fileHex] }, {}],
        ["POST", "/v1/library/files/origin", { version, file_ids: [fileHex], origin: "generated" }, {}],
        // Folder scan, registration, and suggestions
        ["POST", "/v1/library/scan", { root: "root", path: "family" }, {}],
        ["GET", `/v1/library/scan/${"d".repeat(32)}`, undefined, {}],
        ["DELETE", `/v1/library/scan/${"d".repeat(32)}`, undefined, {}],
        ["POST", "/v1/library/import", { version, scan_id: "d".repeat(32), decisions: [] }, {}],
        ["POST", "/v1/library/register", { files: [] }, {}],
        ["POST", "/v1/library/suggest", { root: "root", path: "example.vcf", id: "example" }, {}],
        ["DELETE", "/v1/library/suggest?id=example", undefined, {}],
        // Online-only job rerun & alternate-output flags
        ["POST", "/v1/jobs/qc1/alternate-output?allow_online_only=1", { output: "out.vcf" }, {}],
        ["POST", "/v1/jobs/qc1/rerun", { resume: true, allowOnlineOnly: true }, {}],
    ];
    for (const [method, target, body, extraHeaders] of refusedRoutes) {
        const res = await env.remote(target, { method, body, cookie, headers: extraHeaders });
        assert.equal(res.status, 403, `Remote session must get 403 on ${method} ${target}`);
        // Proxied loopback traffic carrying a remote session cookie still gets 403.
        const proxiedRes = await rawRequest(env.baseURL, target, {
            method,
            body,
            headers: {
                cookie,
                "x-forwarded-proto": "https",
                ...(method === "POST" ? { "content-type": "application/json", origin: `https://127.0.0.1:${env.port}` } : {}),
                ...extraHeaders,
            },
        });
        assert.equal(proxiedRes.status, 403, `Proxied loopback remote session must get 403 on ${method} ${target}`);
        // Direct desktop loopback traffic without x-gfc-token is refused with 401 (never authenticated by wgse_session).
        const loopbackRes = await rawRequest(env.baseURL, target, {
            method,
            body,
            headers: {
                cookie,
                ...(method === "POST" ? { "content-type": "application/json", origin: env.baseURL } : {}),
                ...extraHeaders,
            },
        });
        assert.equal(loopbackRes.status, 401, `Unauthenticated loopback API request must get 401 on ${method} ${target}`);
    }
    assert.deepEqual(env.upstreamRequests, [], "Refused remote requests must never reach the local CLI server");

    // Read-only remote avatar route requires auth (401 without session) and succeeds for a signed-in remote session.
    const remotePhoto = `/api/next/people/${env.personId}/photo?v=1`;
    assert.equal((await env.remote(remotePhoto)).status, 401);
    const photoGet = await env.remote(remotePhoto, { cookie });
    assert.equal(photoGet.status, 200);
    assert.equal(photoGet.headers["content-type"], "image/png");
    assert.equal(photoGet.headers["x-content-type-options"], "nosniff");
    assert.deepEqual(photoGet.buffer, env.photoPng);
    const photoHead = await env.remote(remotePhoto, { method: "HEAD", cookie });
    assert.equal(photoHead.status, 200);
    assert.equal(photoHead.buffer.length, 0);
    const photoNotModified = await env.remote(remotePhoto, { cookie, headers: { "if-none-match": env.photoEtag } });
    assert.equal(photoNotModified.status, 304);
    // A stray wgse_file cookie alongside wgse_session does not break read-only photo fetches.
    const photoWithFileCookie = await env.remote(remotePhoto, { cookie: `${cookie}; wgse_file=stale` });
    assert.equal(photoWithFileCookie.status, 200);

    // Online-only library entries still fail with 409 for remote sessions (never triggering cloud hydration).
    const onlineOnlyPrep = await env.remote(`/api/next/files/library/${env.onlineOnlyLibraryId}/download`, {
        method: "POST",
        cookie,
    });
    assert.equal(onlineOnlyPrep.status, 409);
    assert.match(onlineOnlyPrep.json().error, /Make cloud-only\.vcf\.gz available on this device first\./);
});

function failRenamesOnto(t, basename) {
    const require = createRequire(import.meta.url);
    const fsPromises = require("node:fs/promises");
    const originalRename = fsPromises.rename;
    const control = { failing: false, failNext: 0, failures: 0 };
    fsPromises.rename = async (from, to) => {
        if ((control.failing || control.failNext > 0) && path.basename(String(to)) === basename) {
            if (control.failNext > 0) control.failNext -= 1;
            control.failures += 1;
            throw Object.assign(new Error(`EIO: i/o error, rename '${from}'`), { code: "EIO" });
        }
        return originalRename(from, to);
    };
    syncBuiltinESMExports();
    t.after(() => {
        fsPromises.rename = originalRename;
        syncBuiltinESMExports();
    });
    return control;
}

function createTestRemoteListener(t, getHandler, getDesktopPort, options = {}) {
    const remoteListener = createRemoteListener({
        getDesktopPort,
        handleRequest: (req, res) => getHandler()(req, res),
        discoverAddresses: async () => ({
            hostnames: ["192.168.1.42"],
            targets: [{ host: "192.168.1.42", kind: "lan" }],
        }),
        ...options,
    });
    t.after(() => remoteListener.stop());
    return remoteListener;
}

async function createWildcardLanClient(t, env) {
    env.context.wildcardHost = true;
    // A primary server launched with --host 0.0.0.0, reached by a LAN client that sends a loopback Host header.
    const wildcard = createServer((req, res) => {
        Object.defineProperty(req.socket, "remoteAddress", { value: "192.168.1.77", configurable: true });
        Object.defineProperty(req.socket, "localAddress", { value: "192.168.1.42", configurable: true });
        env.handler(req, res);
    }).listen(0, "0.0.0.0");
    await once(wildcard, "listening");
    t.after(() => {
        wildcard.closeAllConnections();
        return new Promise((resolve) => wildcard.close(resolve));
    });
    const wildcardPort = wildcard.address().port;
    return (target, { method = "GET", body, cookie } = {}) => {
        const host = `127.0.0.1:${wildcardPort}`;
        return rawRequest(`http://127.0.0.1:${wildcardPort}`, target, {
            method,
            body,
            headers: {
                host,
                ...(method === "POST" ? { "content-type": "application/json", origin: `http://${host}` } : {}),
                ...(cookie ? { cookie } : {}),
            },
        });
    };
}

test("#2273: a failed revocation write stays pending and a retried sign-out, logout or Sign out all writes it before succeeding", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "pending-revoke-pw" } });
    const storeFile = path.join(env.tempRoot, "remote-sessions.json");
    const persistedIds = async () => JSON.parse(await readFile(storeFile, "utf8")).map((s) => s.id);
    const signIn = async () => {
        const res = await env.remote("/api/remote-access/login", { method: "POST", body: { password: "pending-revoke-pw" } });
        assert.equal(res.status, 200);
        return { id: res.json().session.id, cookie: cookiePair(res.headers["set-cookie"]) };
    };
    const a = await signIn();
    const b = await signIn();
    const c = await signIn();
    const d = await signIn();
    const sessionWrites = failRenamesOnto(t, "remote-sessions.json");

    // Per-device sign-out: the write fails after A left memory, so A is refused now but still on disk.
    sessionWrites.failing = true;
    assert.equal((await env.desktop("/api/remote-access/sessions/revoke", { body: { id: a.id } })).status, 500);
    assert.equal((await env.remote("/api/next/library", { cookie: a.cookie })).status, 401);
    assert.ok((await persistedIds()).includes(a.id), "The failed write leaves A on disk");
    const pendingStatus = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.equal(pendingStatus.pendingRevocations, true, "Settings learns a sign-out is waiting to be saved");
    assert.equal(pendingStatus.sessions.some((s) => s.id === a.id), false);
    // A retry while the disk still fails must not report success.
    assert.equal((await env.desktop("/api/remote-access/sessions/revoke", { body: { id: a.id } })).status, 500);
    sessionWrites.failing = false;
    const retried = await env.desktop("/api/remote-access/sessions/revoke", { body: { id: a.id } });
    assert.equal(retried.status, 200);
    assert.equal(retried.json().pendingRevocations, false);
    assert.equal((await env.desktop("/api/remote-access/status", { method: "GET" })).json().pendingRevocations, false);
    assert.deepEqual((await persistedIds()).sort(), [b.id, c.id, d.id].sort());

    // Logout: the retry no longer finds B in memory, but still writes its revocation before answering 200.
    sessionWrites.failing = true;
    assert.equal((await env.remote("/api/remote-access/logout", { method: "POST", body: {}, cookie: b.cookie })).status, 500);
    assert.ok((await persistedIds()).includes(b.id));
    assert.equal((await env.remote("/api/remote-access/logout", { method: "POST", body: {}, cookie: b.cookie })).status, 500);
    sessionWrites.failing = false;
    const loggedOut = await env.remote("/api/remote-access/logout", { method: "POST", body: {}, cookie: b.cookie });
    assert.equal(loggedOut.status, 200);
    assert.match(String(loggedOut.headers["set-cookie"]), /Max-Age=0/);
    assert.deepEqual((await persistedIds()).sort(), [c.id, d.id].sort());

    // Sign out all: memory is already empty on the retry, which must still write the revocations.
    sessionWrites.failing = true;
    assert.equal((await env.desktop("/api/remote-access/sessions/revoke", { body: { all: true } })).status, 500);
    assert.deepEqual((await persistedIds()).sort(), [c.id, d.id].sort());
    const emptyButPending = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.deepEqual(emptyButPending.sessions, []);
    assert.equal(emptyButPending.pendingRevocations, true, "Pending sign-outs stay visible when no live session is left");
    sessionWrites.failing = false;
    assert.equal((await env.desktop("/api/remote-access/sessions/revoke", { body: { all: true } })).status, 200);
    assert.deepEqual(await persistedIds(), []);
    assert.ok(sessionWrites.failures >= 5);

    // A restart with the same password restores nothing.
    const passwordHash = parseToml(await readFile(env.configFile, "utf8")).remote_access.password_hash;
    const restarted = new RemoteAccessStore({ storePath: () => storeFile });
    for (const session of [a, b, c, d]) {
        assert.equal(await restarted.authenticate(session.cookie, passwordFingerprint(passwordHash)), undefined);
    }
});

test("#2273: a store that reloads its file keeps pending revocations out until a write succeeds", async (t) => {
    const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-pending-revoke-"));
    t.after(() => rm(tempRoot, { force: true, recursive: true }));
    let storeFile = path.join(tempRoot, "first", "remote-sessions.json");
    const fp = passwordFingerprint("scrypt$ln=15,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB");
    const store = new RemoteAccessStore({ storePath: () => storeFile });
    const { session, cookieValue } = await store.createSession(fp, "Mozilla/5.0 (iPhone) Safari/604.1");
    const sessionWrites = failRenamesOnto(t, "remote-sessions.json");
    sessionWrites.failing = true;
    await assert.rejects(() => store.revokeSession(session.id), /EIO/);

    // Switching to another store file and back re-reads the stale file; the pending revocation keeps the session out.
    const firstFile = storeFile;
    storeFile = path.join(tempRoot, "second", "remote-sessions.json");
    assert.deepEqual(await store.listSessions(fp), []);
    storeFile = firstFile;
    assert.deepEqual(await store.listSessions(fp), []);
    assert.equal(await store.authenticate(`wgse_session=${cookieValue}`, fp), undefined);

    sessionWrites.failing = false;
    await store.flushPendingRevocations();
    assert.deepEqual(JSON.parse(await readFile(firstFile, "utf8")), []);
});

let activeStoreFileIoPatch;

/**
 * Fails or holds renames onto one store file and fails or holds one read of it, so a test can order a load against a
 * write. Setting `failingReadCode` fails every read of it until it is cleared.
 */
function controlStoreFileIo(t, file) {
    if (!activeStoreFileIoPatch) {
        const require = createRequire(import.meta.url);
        const fsPromises = require("node:fs/promises");
        const { readFile: originalReadFile, rename: originalRename } = fsPromises;
        const active = [];
        fsPromises.rename = async (from, to) => {
            const target = String(to);
            for (const entry of [...active].reverse()) {
                if (entry.file !== target || !active.includes(entry)) continue;
                if (entry.control.failRenames) {
                    throw Object.assign(new Error(`EIO: i/o error, rename '${from}'`), { code: "EIO" });
                }
                const hold = entry.takeRenameHold();
                if (hold) {
                    hold.didReach = true;
                    hold.reached.resolve();
                    await hold.released.promise;
                }
            }
            return originalRename(from, to);
        };
        fsPromises.readFile = async (target, options) => {
            const targetPath = String(target);
            const readFailureCode = [...active].reverse()
                .find((entry) => entry.file === targetPath && entry.hasReadFailure())
                ?.takeReadFailure();
            if (readFailureCode) {
                throw Object.assign(new Error(`${readFailureCode}: read failed, open '${targetPath}'`), { code: readFailureCode });
            }
            const hold = [...active].reverse()
                .find((entry) => entry.file === targetPath && entry.hasReadHold())
                ?.takeReadHold();
            if (!hold) return originalReadFile(target, options);
            // Take the contents when the read starts, as a read that opened the file before a rename would.
            hold.contents = readFileSync(target, options);
            hold.reached.resolve();
            await hold.released.promise;
            return hold.contents;
        };
        syncBuiltinESMExports();
        activeStoreFileIoPatch = {
            active,
            restore() {
                fsPromises.rename = originalRename;
                fsPromises.readFile = originalReadFile;
                syncBuiltinESMExports();
            },
        };
    }
    const patch = activeStoreFileIoPatch;
    let renameHold;
    let readHold;
    let readFailureCode;
    const control = {
        failRenames: false,
        failingReadCode: undefined,
        failNextRead(code) {
            readFailureCode = code;
        },
        holdNextRename() {
            const hold = { reached: Promise.withResolvers(), released: Promise.withResolvers(), didReach: false };
            renameHold = hold;
            return {
                reached: hold.reached.promise,
                isReached: () => hold.didReach,
                release: () => hold.released.resolve(),
            };
        },
        holdNextRead() {
            const hold = { reached: Promise.withResolvers(), released: Promise.withResolvers(), contents: undefined };
            readHold = hold;
            return {
                reached: hold.reached.promise,
                release: () => hold.released.resolve(),
                contents: () => hold.contents,
            };
        },
    };
    const entry = {
        file,
        control,
        takeRenameHold() {
            const hold = renameHold;
            renameHold = undefined;
            return hold;
        },
        hasReadHold: () => Boolean(readHold),
        hasReadFailure: () => Boolean(readFailureCode ?? control.failingReadCode),
        takeReadFailure() {
            const code = readFailureCode ?? control.failingReadCode;
            readFailureCode = undefined;
            return code;
        },
        takeReadHold() {
            const hold = readHold;
            readHold = undefined;
            return hold;
        },
    };
    patch.active.push(entry);
    t.after(() => {
        const index = patch.active.indexOf(entry);
        if (index !== -1) patch.active.splice(index, 1);
        if (patch.active.length === 0 && activeStoreFileIoPatch === patch) {
            activeStoreFileIoPatch = undefined;
            patch.restore();
        }
    });
    return control;
}

test("nested controlStoreFileIo controls restore original fs.promises.readFile and rename", async (t) => {
    const require = createRequire(import.meta.url);
    const fsPromises = require("node:fs/promises");
    const { readFile: originalReadFile, rename: originalRename } = fsPromises;

    await t.test("two controls in the same test and a nested subtest", async (subtest) => {
        controlStoreFileIo(subtest, "/tmp/first-store.json");
        controlStoreFileIo(subtest, "/tmp/second-store.json");
        assert.notEqual(fsPromises.readFile, originalReadFile);
        assert.notEqual(fsPromises.rename, originalRename);
        await subtest.test("inner control cleans up without restoring outer patch", (nested) => {
            controlStoreFileIo(nested, "/tmp/third-store.json");
        });
        assert.notEqual(fsPromises.readFile, originalReadFile);
        assert.notEqual(fsPromises.rename, originalRename);
    });

    assert.equal(fsPromises.readFile, originalReadFile);
    assert.equal(fsPromises.rename, originalRename);
    assert.equal(readFile, originalReadFile);
    assert.equal(rename, originalRename);
});

test("#2334: a store reload that overlaps a revocation retry to the same file can't reinstate the revoked session", async (t) => {
    const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-overlapping-load-"));
    t.after(() => rm(tempRoot, { force: true, recursive: true }));
    const firstFile = path.join(tempRoot, "first", "remote-sessions.json");
    let storeFile = firstFile;
    const fp = passwordFingerprint("scrypt$ln=15,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB");
    const store = new RemoteAccessStore({ storePath: () => storeFile });
    const { session, cookieValue } = await store.createSession(fp, "Mozilla/5.0 (iPhone) Safari/604.1");
    const io = controlStoreFileIo(t, firstFile);
    io.failRenames = true;
    await assert.rejects(() => store.revokeSession(session.id), /EIO/);
    io.failRenames = false;

    // The retry's write stalls just before it renames the contents without the session into place.
    const heldRename = io.holdNextRename();
    const retry = store.flushPendingRevocations();
    await heldRename.reached;
    // Meanwhile the active store switches away and back, which reloads the first file.
    storeFile = path.join(tempRoot, "second", "remote-sessions.json");
    assert.deepEqual(await store.listSessions(fp), []);
    storeFile = firstFile;
    const heldRead = io.holdNextRead();
    const reload = store.listSessions(fp);
    // The write finishes and clears the pending revocation before the reload finishes.
    heldRename.release();
    await retry;
    heldRead.release();

    assert.deepEqual(await reload, []);
    assert.deepEqual(JSON.parse(heldRead.contents()), [], "The reload reads the file only after the write");
    assert.equal(await store.authenticate(`wgse_session=${cookieValue}`, fp), undefined);
    assert.equal(store.hasPendingRevocations(), false);
    assert.deepEqual(JSON.parse(await readFile(firstFile, "utf8")), []);
});

/** Matches the error a store file that can't be read or parsed fails a session change with; `causeCode` is its read error. */
function isUnreadableStoreError(causeCode) {
    return (error) => error.code === "remote_session_store_unreadable"
        && (causeCode === undefined || error.cause?.code === causeCode);
}

/** Creates a store over switchable files: secondFile has one session, and firstFile is loaded with an earlier-expiring and a live session. */
async function setupSwitchableSessionStores(t) {
    const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-store-switch-"));
    t.after(() => rm(tempRoot, { force: true, recursive: true }));
    const firstFile = path.join(tempRoot, "first", "remote-sessions.json");
    const secondFile = path.join(tempRoot, "second", "remote-sessions.json");
    const thirdFile = path.join(tempRoot, "third", "remote-sessions.json");
    let storeFile = firstFile;
    let nowMs = Date.parse("2026-06-01T00:00:00.000Z");
    const fp = passwordFingerprint("scrypt$ln=15,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB");
    const store = new RemoteAccessStore({
        storePath: () => storeFile,
        now: () => nowMs,
        expiryCheckIntervalMs: 60_000,
    });
    t.after(() => store.destroyActiveResponses());
    const expiring = await store.createSession(fp, "Mozilla/5.0 (iPhone) Safari/604.1");
    nowMs += 24 * 60 * 60 * 1000;
    storeFile = secondFile;
    const second = await store.createSession(fp, "Mozilla/5.0 (Macintosh) Safari/604.1");
    storeFile = firstFile;
    const live = await store.createSession(fp, "Mozilla/5.0 (Linux; Android 15) Chrome/130.0");
    return {
        firstFile,
        secondFile,
        thirdFile,
        fp,
        store,
        second,
        expiring,
        live,
        setStoreFile(next) { storeFile = next; },
        setNowMs(next) { nowMs = next; },
        readIds: async (file) => JSON.parse(await readFile(file, "utf8")).map((s) => s.id),
    };
}

test("#2342: sweepExpired after a workspace switch writes to the loaded store file, not the new one", async (t) => {
    const {
        firstFile, secondFile, thirdFile, fp, store, second, expiring, live, setStoreFile, setNowMs, readIds,
    } = await setupSwitchableSessionStores(t);
    const expiringRes = { destroyed: false, writableEnded: false, destroy() { this.destroyed = true; } };
    const liveRes = { destroyed: false, writableEnded: false, destroy() { this.destroyed = true; } };
    assert.ok(store.trackResponse(expiring.session.id, expiringRes));
    assert.ok(store.trackResponse(live.session.id, liveRes));

    // Switch workspace before ensureLoaded() runs, then expire one of firstFile's sessions and sweep.
    setStoreFile(secondFile);
    setNowMs(Date.parse(expiring.session.expiresAt) + 1);
    const io = controlStoreFileIo(t, firstFile);
    const heldRename = io.holdNextRename();
    t.after(() => heldRename.release());
    const sweep = store.sweepExpired();
    await Promise.race([heldRename.reached, sweep]);
    assert.equal(heldRename.isReached(), true, "sweepExpired must persist to the loaded store file, not the newly active one");
    assert.equal(expiringRes.destroyed, true);
    assert.equal(liveRes.destroyed, false);

    // The newly active store file keeps only its own session and contains none of firstFile's sessions.
    assert.deepEqual(await readIds(secondFile), [second.session.id]);
    assert.deepEqual((await store.listSessions(fp)).map((s) => s.id), [second.session.id]);
    assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);

    // Switching back reloads firstFile through its per-file queue, after the sweep write finishes.
    setStoreFile(firstFile);
    const heldRead = io.holdNextRead();
    t.after(() => heldRead.release());
    const reload = store.listSessions(fp);
    heldRename.release();
    await sweep;
    heldRead.release();

    assert.deepEqual((await reload).map((s) => s.id), [live.session.id]);
    assert.deepEqual(JSON.parse(heldRead.contents()).map((s) => s.id), [live.session.id]);
    assert.deepEqual(await readIds(firstFile), [live.session.id]);
    assert.deepEqual(await readIds(secondFile), [second.session.id]);
    assert.equal((await store.authenticate(`wgse_session=${live.cookieValue}`, fp))?.id, live.session.id);
    assert.equal(await store.authenticate(`wgse_session=${expiring.cookieValue}`, fp), undefined);
    assert.equal(store.hasPendingRevocations(), false);

    // Sweeping after switching to a workspace with no store file yet does not create that file.
    setStoreFile(thirdFile);
    setNowMs(Date.parse(live.session.expiresAt) + 1);
    await store.sweepExpired();
    assert.equal(liveRes.destroyed, true);
    await assert.rejects(() => readFile(thirdFile, "utf8"), { code: "ENOENT" });
    assert.deepEqual(await readIds(firstFile), []);
    assert.deepEqual(await store.listSessions(fp), []);
    setStoreFile(firstFile);
    assert.deepEqual(await store.listSessions(fp), []);
});

test("#2342: trackResponse on an expired session after a workspace switch writes to the loaded store file, not the new one", async (t) => {
    const {
        firstFile, secondFile, fp, store, second, expiring, live, setStoreFile, setNowMs, readIds,
    } = await setupSwitchableSessionStores(t);
    setStoreFile(secondFile);
    setNowMs(Date.parse(expiring.session.expiresAt) + 1);

    const secondIo = controlStoreFileIo(t, secondFile);
    const firstIo = controlStoreFileIo(t, firstFile);
    const secondRename = secondIo.holdNextRename();
    const firstRename = firstIo.holdNextRename();
    t.after(() => {
        firstRename.release();
        secondRename.release();
    });

    const tracked = store.trackResponse(expiring.session.id, { destroyed: false, writableEnded: false, destroy() {} });
    assert.equal(tracked, undefined);
    await Promise.race([firstRename.reached, secondRename.reached]);
    assert.equal(secondRename.isReached(), false, "trackResponse must not write to the newly active store file");
    assert.equal(firstRename.isReached(), true, "trackResponse must persist to the loaded store file");

    assert.deepEqual(await readIds(secondFile), [second.session.id]);
    assert.deepEqual((await store.listSessions(fp)).map((s) => s.id), [second.session.id]);

    setStoreFile(firstFile);
    const heldRead = firstIo.holdNextRead();
    t.after(() => heldRead.release());
    const reload = store.listSessions(fp);
    firstRename.release();
    heldRead.release();

    assert.deepEqual((await reload).map((s) => s.id), [live.session.id]);
    assert.deepEqual(JSON.parse(heldRead.contents()).map((s) => s.id), [live.session.id]);
    assert.deepEqual(await readIds(firstFile), [live.session.id]);
    assert.deepEqual(await readIds(secondFile), [second.session.id]);
    assert.equal(store.hasPendingRevocations(), false);
});

test("#2342: overlapping store loads across workspace switches keep each store's sessions in its own file", async (t) => {
    const {
        firstFile, secondFile, thirdFile, fp, store, second, expiring, live, setStoreFile, readIds,
    } = await setupSwitchableSessionStores(t);
    const secondIo = controlStoreFileIo(t, secondFile);
    const heldSecondRead = secondIo.holdNextRead();
    t.after(() => heldSecondRead.release());

    setStoreFile(secondFile);
    const createOnSecond = store.createSession(fp, "Mozilla/5.0 (iPad) Safari/604.1");
    await heldSecondRead.reached;

    // While secondFile's load is in flight, switch to thirdFile and trigger another load.
    setStoreFile(thirdFile);
    const listThird = store.listSessions(fp);
    heldSecondRead.release();

    const created = await createOnSecond;
    assert.deepEqual(await listThird, []);
    assert.deepEqual((await readIds(firstFile)).sort(), [expiring.session.id, live.session.id].sort());
    assert.deepEqual((await readIds(secondFile)).sort(), [second.session.id, created.session.id].sort());
    await assert.rejects(() => readFile(thirdFile, "utf8"), { code: "ENOENT" });
});

test("#2358: logout after a workspace switch revokes the session in the store file it authenticated against, never the new one", async (t) => {
    const {
        firstFile, secondFile, fp, store, expiring, live, setStoreFile, readIds,
    } = await setupSwitchableSessionStores(t);
    assert.equal((await store.authenticate(`wgse_session=${live.cookieValue}`, fp))?.id, live.session.id);
    const secondBefore = await readFile(secondFile, "utf8");
    const secondIo = controlStoreFileIo(t, secondFile);
    secondIo.failRenames = true;

    // The workspace switches before the logout route revokes the session it authenticated under the first store.
    setStoreFile(secondFile);
    const firstIo = controlStoreFileIo(t, firstFile);
    const heldRename = firstIo.holdNextRename();
    t.after(() => heldRename.release());
    const logout = store.revokeSession(live.session.id);
    await Promise.race([heldRename.reached, logout]);
    assert.equal(heldRename.isReached(), true, "Logout must write the store file the session authenticated against");

    // Switching back reloads the first file through its queue, after the logout write.
    setStoreFile(firstFile);
    const heldRead = firstIo.holdNextRead();
    t.after(() => heldRead.release());
    const reload = store.authenticate(`wgse_session=${live.cookieValue}`, fp);
    heldRename.release();
    assert.equal(await logout, true);
    heldRead.release();

    assert.equal(await reload, undefined, "The signed-out session is refused after switching back");
    assert.deepEqual(JSON.parse(heldRead.contents()).map((s) => s.id), [expiring.session.id]);
    assert.deepEqual(await readIds(firstFile), [expiring.session.id]);
    assert.equal((await store.authenticate(`wgse_session=${expiring.cookieValue}`, fp))?.id, expiring.session.id);
    assert.equal(await readFile(secondFile, "utf8"), secondBefore, "The newly active store file is never written");
    assert.equal(store.hasPendingRevocations(), false);
    const restarted = new RemoteAccessStore({ storePath: () => firstFile });
    assert.equal(await restarted.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
});

test("#2358: a failed logout write to the original store file stays pending under that file until a retry writes it", async (t) => {
    const {
        firstFile, secondFile, fp, store, expiring, live, setStoreFile, readIds,
    } = await setupSwitchableSessionStores(t);
    assert.equal((await store.authenticate(`wgse_session=${live.cookieValue}`, fp))?.id, live.session.id);
    const secondBefore = await readFile(secondFile, "utf8");
    const secondIo = controlStoreFileIo(t, secondFile);
    secondIo.failRenames = true;
    const firstIo = controlStoreFileIo(t, firstFile);
    firstIo.failRenames = true;

    setStoreFile(secondFile);
    await assert.rejects(() => store.revokeSession(live.session.id), /EIO/);
    assert.equal(store.hasPendingRevocations(), true, "Settings learns a sign-out is waiting to be saved");
    assert.ok((await readIds(firstFile)).includes(live.session.id), "The failed write leaves the session on disk");

    // While the write is pending, switching back to the first store keeps the session out.
    setStoreFile(firstFile);
    assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
    setStoreFile(secondFile);
    assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
    // A retry while the first file still fails must not report success.
    await assert.rejects(() => store.flushPendingRevocations(), /EIO/);
    assert.equal(store.hasPendingRevocations(), true);

    // The logout retry from the second store writes the first file.
    firstIo.failRenames = false;
    await store.flushPendingRevocations();
    assert.equal(store.hasPendingRevocations(), false);
    assert.deepEqual(await readIds(firstFile), [expiring.session.id]);
    assert.equal(await readFile(secondFile, "utf8"), secondBefore, "The newly active store file is never written");
    setStoreFile(firstFile);
    assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
    const restarted = new RemoteAccessStore({ storePath: () => firstFile });
    assert.equal(await restarted.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
});

test("#2358: a read error on the original store file fails the logout and keeps the revocation pending until a retry", async (t) => {
    const {
        firstFile, secondFile, fp, store, expiring, live, setStoreFile, readIds,
    } = await setupSwitchableSessionStores(t);
    assert.equal((await store.authenticate(`wgse_session=${live.cookieValue}`, fp))?.id, live.session.id);
    const firstIo = controlStoreFileIo(t, firstFile);
    firstIo.failNextRead("EBUSY");

    setStoreFile(secondFile);
    await assert.rejects(() => store.revokeSession(live.session.id), isUnreadableStoreError("EBUSY"));
    assert.equal(store.hasPendingRevocations(), true, "An unreadable store file must not drop the revocation");
    assert.ok((await readIds(firstFile)).includes(live.session.id));
    setStoreFile(firstFile);
    assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
    setStoreFile(secondFile);

    await store.flushPendingRevocations();
    assert.equal(store.hasPendingRevocations(), false);
    assert.deepEqual(await readIds(firstFile), [expiring.session.id]);
    setStoreFile(firstFile);
    assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
    const restarted = new RemoteAccessStore({ storePath: () => firstFile });
    assert.equal(await restarted.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
});

test("#2358: logout revokes a session in every bundle store file that holds a copy of it", async (t) => {
    const {
        firstFile, secondFile, thirdFile, fp, store, expiring, live, setStoreFile, readIds,
    } = await setupSwitchableSessionStores(t);
    // The second bundle's store was copied from the first, so it holds the same sessions too.
    await writeFile(secondFile, await readFile(firstFile, "utf8"));
    setStoreFile(secondFile);
    assert.equal((await store.authenticate(`wgse_session=${live.cookieValue}`, fp))?.id, live.session.id);
    setStoreFile(firstFile);
    assert.equal((await store.authenticate(`wgse_session=${live.cookieValue}`, fp))?.id, live.session.id);

    setStoreFile(thirdFile);
    assert.equal(await store.revokeSession(live.session.id), true);
    assert.equal(store.hasPendingRevocations(), false);
    assert.deepEqual(await readIds(firstFile), [expiring.session.id]);
    assert.deepEqual(await readIds(secondFile), [expiring.session.id]);
    for (const storeFile of [firstFile, secondFile]) {
        setStoreFile(storeFile);
        assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
    }
});

test("#2358: Sign out all after a workspace switch revokes sessions in every store file this process loaded", async (t) => {
    const {
        firstFile, secondFile, thirdFile, fp, store, second, expiring, live, setStoreFile, readIds,
    } = await setupSwitchableSessionStores(t);
    setStoreFile(secondFile);
    assert.deepEqual((await store.listSessions(fp)).map((s) => s.id), [second.session.id]);
    setStoreFile(thirdFile);

    await store.revokeAll();
    assert.equal(store.hasPendingRevocations(), false);
    assert.deepEqual(await readIds(firstFile), []);
    assert.deepEqual(await readIds(secondFile), []);
    await assert.rejects(() => readFile(thirdFile, "utf8"), { code: "ENOENT" });
    for (const [storeFile, session] of [[firstFile, expiring], [firstFile, live], [secondFile, second]]) {
        setStoreFile(storeFile);
        assert.equal(await store.authenticate(`wgse_session=${session.cookieValue}`, fp), undefined);
    }
});

/** Loads the first store, switches to the second, reloads the first during a transient read error, then switches back. */
async function reloadFirstStoreDuringReadError(t, stores) {
    const { firstFile, secondFile, fp, store, second, expiring, live, setStoreFile, readIds } = stores;
    const firstIo = controlStoreFileIo(t, firstFile);
    setStoreFile(secondFile);
    assert.deepEqual((await store.listSessions(fp)).map((s) => s.id), [second.session.id]);
    setStoreFile(firstFile);
    firstIo.failNextRead("EBUSY");
    assert.deepEqual(await store.listSessions(fp), [], "An unreadable store file must authenticate no session");
    // A failed read is retried on the next request, so fail that one too.
    firstIo.failNextRead("EBUSY");
    assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
    assert.deepEqual((await readIds(firstFile)).sort(), [expiring.session.id, live.session.id].sort());
    setStoreFile(secondFile);
    assert.deepEqual((await store.listSessions(fp)).map((s) => s.id), [second.session.id]);
    return firstIo;
}

test("#2358: Sign out all after a transient read error on a reloaded store still revokes that store's sessions", async (t) => {
    const stores = await setupSwitchableSessionStores(t);
    const { firstFile, secondFile, fp, store, second, expiring, live, setStoreFile, readIds } = stores;
    await reloadFirstStoreDuringReadError(t, stores);

    await store.revokeAll();
    assert.equal(store.hasPendingRevocations(), false);
    assert.deepEqual(await readIds(firstFile), []);
    assert.deepEqual(await readIds(secondFile), []);
    for (const [storeFile, session] of [[firstFile, expiring], [firstFile, live], [secondFile, second]]) {
        setStoreFile(storeFile);
        assert.equal(await store.authenticate(`wgse_session=${session.cookieValue}`, fp), undefined);
    }
});

test("#2358: logout after a transient read error on a reloaded store revokes there or rejects with the revocation pending", async (t) => {
    const stores = await setupSwitchableSessionStores(t);
    const { firstFile, fp, store, expiring, live, setStoreFile, readIds } = stores;
    const firstIo = await reloadFirstStoreDuringReadError(t, stores);

    firstIo.failNextRead("EBUSY");
    await assert.rejects(() => store.revokeSession(live.session.id), isUnreadableStoreError("EBUSY"));
    assert.equal(store.hasPendingRevocations(), true, "An unreadable store file must not drop the revocation");
    assert.ok((await readIds(firstFile)).includes(live.session.id));

    setStoreFile(firstFile);
    assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
    await store.flushPendingRevocations();
    assert.equal(store.hasPendingRevocations(), false);
    assert.deepEqual(await readIds(firstFile), [expiring.session.id]);
    const restarted = new RemoteAccessStore({ storePath: () => firstFile });
    assert.equal(await restarted.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
});

test("#2377: revoking one session after a failed reload of the active store rewrites its file and keeps the other session", async (t) => {
    const { firstFile, secondFile, fp, store, second, expiring, live, setStoreFile, readIds } = await setupSwitchableSessionStores(t);
    const firstIo = controlStoreFileIo(t, firstFile);
    setStoreFile(secondFile);
    assert.deepEqual((await store.listSessions(fp)).map((s) => s.id), [second.session.id]);
    setStoreFile(firstFile);
    firstIo.failNextRead("EBUSY");
    assert.deepEqual(await store.listSessions(fp), [], "An unreadable store file must authenticate no session");

    // The reload inside the revocation fails again, so the revocation rewrites the file from disk, not from memory.
    firstIo.failNextRead("EBUSY");
    assert.equal(await store.revokeSession(live.session.id), true);
    assert.equal(store.hasPendingRevocations(), false);
    assert.deepEqual(await readIds(firstFile), [expiring.session.id]);
    assert.equal((await store.authenticate(`wgse_session=${expiring.cookieValue}`, fp))?.id, expiring.session.id);
    assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
    assert.deepEqual(await readIds(secondFile), [second.session.id]);
});

/**
 * Kinds of active store file a reload can't read: a persistent read error, contents that aren't a session list, the
 * empty file a crash could leave, and a directory. `replaceable` says whether Sign out all can rename a file over it.
 */
const unreadableActiveStores = {
    "an unreadable active store": {
        causeCode: "EBUSY",
        replaceable: true,
        break: (io) => { io.failingReadCode = "EBUSY"; },
        repair: (io) => { io.failingReadCode = undefined; },
    },
    "a corrupt active store": {
        causeCode: undefined,
        replaceable: true,
        break: async (_io, file) => { await writeFile(file, "[{\"id\": truncated"); },
        repair: async (_io, file, bytes) => { await writeFile(file, bytes); },
    },
    "an empty active store file": {
        causeCode: undefined,
        replaceable: true,
        break: async (_io, file) => { await writeFile(file, ""); },
        repair: async (_io, file, bytes) => { await writeFile(file, bytes); },
    },
    "a directory at the active store path": {
        causeCode: "EISDIR",
        replaceable: false,
        break: async (_io, file) => {
            await rm(file);
            await mkdir(file);
        },
        repair: async (_io, file, bytes) => {
            await rm(file, { recursive: true });
            await writeFile(file, bytes);
        },
    },
};

/** A store file's bytes, or "directory" when a directory stands in its place; read synchronously past the read control. */
function storeFileSnapshot(file) {
    return statSync(file).isDirectory() ? "directory" : readFileSync(file);
}

/** Loads the first store, switches to the second, then makes the first unreadable and switches back to reload it. */
async function reloadUnreadableActiveStore(t, stores, kind) {
    const { firstFile, secondFile, fp, store, second, setStoreFile } = stores;
    const io = controlStoreFileIo(t, firstFile);
    const originalBytes = await readFile(firstFile);
    setStoreFile(secondFile);
    assert.deepEqual((await store.listSessions(fp)).map((s) => s.id), [second.session.id]);
    await kind.break(io, firstFile);
    const brokenSnapshot = storeFileSnapshot(firstFile);
    setStoreFile(firstFile);
    assert.deepEqual(await store.listSessions(fp), [], "A store file that can't be read must authenticate no session");
    return {
        io,
        assertUnchanged: (message) => assert.deepEqual(storeFileSnapshot(firstFile), brokenSnapshot, message),
        repair: () => kind.repair(io, firstFile, originalBytes),
    };
}

for (const [label, kind] of Object.entries(unreadableActiveStores)) {
    test(`#2377: with ${label}, revoking one session fails without writing and other sessions stay valid`, async (t) => {
        const stores = await setupSwitchableSessionStores(t);
        const { firstFile, fp, store, expiring, live, readIds } = stores;
        const active = await reloadUnreadableActiveStore(t, stores, kind);

        await assert.rejects(() => store.revokeSession(live.session.id), isUnreadableStoreError(kind.causeCode));
        active.assertUnchanged("A failed revocation must not write over a store file it couldn't read");
        assert.equal(store.hasPendingRevocations(), true, "The revocation stays pending until the store file can be read");

        await active.repair();
        assert.equal((await store.authenticate(`wgse_session=${expiring.cookieValue}`, fp))?.id, expiring.session.id);
        assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
        await store.flushPendingRevocations();
        assert.equal(store.hasPendingRevocations(), false);
        assert.deepEqual(await readIds(firstFile), [expiring.session.id]);
    });

    if (kind.replaceable) {
        test(`#2377: with ${label}, Sign out all replaces it with an empty list and signs out every store`, async (t) => {
            const stores = await setupSwitchableSessionStores(t);
            const { firstFile, secondFile, fp, store, second, expiring, live, readIds } = stores;
            const active = await reloadUnreadableActiveStore(t, stores, kind);

            await store.revokeAll();
            assert.deepEqual(JSON.parse(readFileSync(firstFile, "utf8")), []);
            assert.deepEqual(await readIds(secondFile), [], "Sign out all still sweeps every other known store file");
            assert.equal(store.hasPendingRevocations(), false);
            assert.equal(store.activeStoreReadError(), undefined);

            active.io.failingReadCode = undefined;
            const restarted = new RemoteAccessStore({ storePath: () => firstFile });
            for (const session of [expiring, live, second]) {
                assert.equal(await store.authenticate(`wgse_session=${session.cookieValue}`, fp), undefined);
                assert.equal(await restarted.authenticate(`wgse_session=${session.cookieValue}`, fp), undefined);
            }
        });
    }

    test(`#2377: with ${label}, a new session fails without writing it`, async (t) => {
        const stores = await setupSwitchableSessionStores(t);
        const { fp, store } = stores;
        const active = await reloadUnreadableActiveStore(t, stores, kind);

        await assert.rejects(() => store.createSession(fp, "Mozilla/5.0 (iPad) Safari/604.1"), isUnreadableStoreError(kind.causeCode));
        active.assertUnchanged("A new session must not be written over a store file it couldn't read");
        assert.equal(store.hasPendingRevocations(), false);
    });

    test(`#2377: with ${label}, a session it held doesn't authenticate, so its last-seen time isn't saved over it`, async (t) => {
        const stores = await setupSwitchableSessionStores(t);
        const { firstFile, fp, store, expiring, live, setNowMs, readIds } = stores;
        const active = await reloadUnreadableActiveStore(t, stores, kind);

        // A minute later an authenticated session's last-seen time would be saved; the failed reload kept none in memory.
        setNowMs(Date.parse("2026-06-02T00:01:00.000Z"));
        assert.equal(await store.authenticate(`wgse_session=${live.cookieValue}`, fp), undefined);
        active.assertUnchanged("No session change may write over a store file it couldn't read");

        await active.repair();
        assert.equal((await store.authenticate(`wgse_session=${live.cookieValue}`, fp))?.id, live.session.id);
        assert.deepEqual((await readIds(firstFile)).sort(), [expiring.session.id, live.session.id].sort());
    });
}

test("#2377: Sign out all that can't replace an unreadable active store fails, and still signs out every store once it's readable", async (t) => {
    const stores = await setupSwitchableSessionStores(t);
    const { firstFile, secondFile, fp, store, second, expiring, live, readIds } = stores;
    const active = await reloadUnreadableActiveStore(t, stores, unreadableActiveStores["a directory at the active store path"]);

    await assert.rejects(() => store.revokeAll());
    active.assertUnchanged("A failed replacement must leave the unreadable store file as it was");
    assert.deepEqual(await readIds(secondFile), [], "Sign out all still sweeps every other known store file");
    assert.equal(store.activeStoreReadError()?.code, "remote_session_store_unreadable");

    await active.repair();
    for (const session of [expiring, live, second]) {
        assert.equal(await store.authenticate(`wgse_session=${session.cookieValue}`, fp), undefined);
    }
    await store.flushPendingRevocations();
    assert.deepEqual(await readIds(firstFile), []);
});

/** Writes two sessions to a store file with another store, standing in for sessions this process never loaded. */
async function writeUnloadedSessions(t) {
    const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-unloaded-store-"));
    t.after(() => rm(tempRoot, { force: true, recursive: true }));
    const file = path.join(tempRoot, "first", "remote-sessions.json");
    const otherFile = path.join(tempRoot, "second", "remote-sessions.json");
    const fp = passwordFingerprint("scrypt$ln=15,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB");
    const writer = new RemoteAccessStore({ storePath: () => file });
    const sessions = [
        await writer.createSession(fp, "Mozilla/5.0 (iPhone) Safari/604.1"),
        await writer.createSession(fp, "Mozilla/5.0 (Linux; Android 15) Chrome/130.0"),
    ];
    return { file, otherFile, fp, sessions };
}

/** Asserts that no session authenticates from the store file, in this store or in a restarted one. */
async function assertSignedOut(store, file, fp, sessions) {
    assert.deepEqual(JSON.parse(await readFile(file, "utf8")), []);
    const restarted = new RemoteAccessStore({ storePath: () => file });
    for (const { cookieValue } of sessions) {
        assert.equal(await store.authenticate(`wgse_session=${cookieValue}`, fp), undefined);
        assert.equal(await restarted.authenticate(`wgse_session=${cookieValue}`, fp), undefined);
    }
}

test("#2377: Sign out all after a fresh store's first load fails replaces the file, so its sessions can't sign in once it's readable", async (t) => {
    const { file, fp, sessions } = await writeUnloadedSessions(t);
    const io = controlStoreFileIo(t, file);
    io.failingReadCode = "EACCES";
    const store = new RemoteAccessStore({ storePath: () => file });

    await store.revokeAll();
    assert.equal(store.activeStoreReadError(), undefined);
    io.failingReadCode = undefined;
    await assertSignedOut(store, file, fp, sessions);
});

test("#2377: Sign out all replaces a store whose first load failed even when a concurrent request reads it again first", async (t) => {
    const { file, otherFile, fp, sessions } = await writeUnloadedSessions(t);
    let storeFile = otherFile;
    const store = new RemoteAccessStore({ storePath: () => storeFile });
    await store.createSession(fp, "Mozilla/5.0 (Macintosh) Safari/604.1");
    const io = controlStoreFileIo(t, file);
    const otherIo = controlStoreFileIo(t, otherFile);
    storeFile = file;
    io.failingReadCode = "EBUSY";

    // Sign out all stalls writing the other store, and meanwhile the file becomes readable and a request reloads it.
    const otherWrite = otherIo.holdNextRename();
    const signOutAll = store.revokeAll();
    await otherWrite.reached;
    io.failingReadCode = undefined;
    assert.deepEqual(await store.listSessions(fp), [], "A reload must not bring back sessions Sign out all is removing");
    otherWrite.release();

    await signOutAll;
    assert.deepEqual(JSON.parse(await readFile(otherFile, "utf8")), []);
    await assertSignedOut(store, file, fp, sessions);
});

/**
 * Starts Sign out all on a fresh store whose first load of `file` fails, while a request reloads that file just before the
 * replacement is queued, so the reload's read is queued ahead of it. A remote stream that Sign out all closes starts it.
 */
async function signOutAllWithReloadQueuedFirst(t) {
    const { file, otherFile, fp, sessions } = await writeUnloadedSessions(t);
    let storeFile = otherFile;
    const store = new RemoteAccessStore({ storePath: () => storeFile });
    t.after(() => store.destroyActiveResponses());
    const other = await store.createSession(fp, "Mozilla/5.0 (Macintosh) Safari/604.1");
    const io = controlStoreFileIo(t, file);
    storeFile = file;
    io.failNextRead("EBUSY");

    let reload;
    const signOutAll = store.revokeAll();
    // Tracked before Sign out all's load replaces the other store's sessions in memory.
    store.trackResponse(other.session.id, {
        destroyed: false,
        writableEnded: false,
        destroy() { reload = store.listSessions(fp); },
    });
    return { file, fp, sessions, store, io, signOutAll, reload: () => reload };
}

test("#2377: a reload queued before Sign out all's replacement keeps the store unreadable when the replacement fails", async (t) => {
    const { file, fp, sessions, store, io, signOutAll, reload } = await signOutAllWithReloadQueuedFirst(t);
    io.failRenames = true;

    await assert.rejects(signOutAll, /EIO/);
    assert.deepEqual(await reload(), [], "A reload that lands before the replacement must authenticate no session");
    assert.equal(store.activeStoreReadError()?.code, "remote_session_store_unreadable");
    assert.equal(JSON.parse(await readFile(file, "utf8")).length, sessions.length);
    // The retry reads the file again, so it can't resolve while the old sessions are still on disk.
    await assert.rejects(() => store.revokeAll(), /EIO/);

    io.failRenames = false;
    await store.revokeAll();
    await assertSignedOut(store, file, fp, sessions);
});

test("#2377: a reload queued before Sign out all's replacement reads the store as readable once the replacement succeeds", async (t) => {
    const { file, fp, sessions, store, signOutAll, reload } = await signOutAllWithReloadQueuedFirst(t);

    await signOutAll;
    assert.deepEqual(await reload(), []);
    assert.equal(store.activeStoreReadError(), undefined);
    await assertSignedOut(store, file, fp, sessions);
});

/**
 * Fails a fresh store's first load of `file` and Sign out all's replacement of it, then lets reads recover while writes
 * still fail, as in #2398. `markerWriteFails` also fails the write of the marker that keeps the intent across a restart.
 */
async function failSignOutAllReplacement(t, { markerWriteFails = false } = {}) {
    const unloaded = await writeUnloadedSessions(t);
    const marker = `${unloaded.file}.sign-out-all`;
    const io = controlStoreFileIo(t, unloaded.file);
    io.failingReadCode = "EACCES";
    io.failRenames = true;
    controlStoreFileIo(t, marker).failRenames = markerWriteFails;
    const store = new RemoteAccessStore({ storePath: () => unloaded.file });
    await assert.rejects(() => store.revokeAll(), /EIO/);
    io.failingReadCode = undefined;
    return { ...unloaded, marker, io, store };
}

/** Asserts that a Sign out all intent is pending: no session signs in, the file is unreadable and it's still on disk. */
async function assertSignOutAllPending(store, file, fp, sessions) {
    for (const { cookieValue } of sessions) {
        assert.equal(await store.authenticate(`wgse_session=${cookieValue}`, fp), undefined);
    }
    assert.deepEqual(await store.listSessions(fp), []);
    assert.equal(store.hasPendingRevocations(), true, "Settings learns the sign-out is waiting to be saved");
    assert.equal(store.activeStoreReadError()?.code, "remote_session_store_unreadable");
    await assert.rejects(() => store.createSession(fp, "Mozilla/5.0 (iPad) Safari/604.1"), isUnreadableStoreError());
    assert.equal(JSON.parse(await readFile(file, "utf8")).length, sessions.length, "The failed replacement left the file");
}

test("#2398: Sign out all whose first load and replacement both fail keeps its intent until a flush replaces the file", async (t) => {
    const { file, fp, sessions, io, store } = await failSignOutAllReplacement(t);

    await assertSignOutAllPending(store, file, fp, sessions);
    await assert.rejects(() => store.flushPendingRevocations(), /EIO/);
    await assertSignOutAllPending(store, file, fp, sessions);

    io.failRenames = false;
    await store.flushPendingRevocations();
    assert.equal(store.hasPendingRevocations(), false);
    assert.equal(store.activeStoreReadError(), undefined);
    await assertSignedOut(store, file, fp, sessions);
    await assert.rejects(() => stat(`${file}.sign-out-all`), { code: "ENOENT" });
});

test("#2398: a restart after Sign out all's replacement failed keeps the intent, so the old sessions stay signed out", async (t) => {
    const { file, fp, sessions, io } = await failSignOutAllReplacement(t);

    const restarted = new RemoteAccessStore({ storePath: () => file });
    await assertSignOutAllPending(restarted, file, fp, sessions);
    await assert.rejects(() => restarted.flushPendingRevocations(), /EIO/);

    io.failRenames = false;
    await restarted.flushPendingRevocations();
    assert.equal(restarted.hasPendingRevocations(), false);
    await assertSignedOut(restarted, file, fp, sessions);
    const restartedAgain = new RemoteAccessStore({ storePath: () => file });
    assert.deepEqual(await restartedAgain.listSessions(fp), []);
    assert.equal(restartedAgain.hasPendingRevocations(), false);
    assert.equal(restartedAgain.activeStoreReadError(), undefined);
});

test("#2398: two concurrent Sign out all retries replace the file once, so a failed second replacement leaves no marker", async (t) => {
    const { file, fp, marker, io, store } = await failSignOutAllReplacement(t);
    io.failRenames = false;
    const firstReplacement = io.holdNextRename();
    const first = store.revokeAll();
    const second = store.revokeAll();
    await firstReplacement.reached;
    // Only the second retry's replacement would fail, after writing its own marker.
    io.failRenames = true;
    firstReplacement.release();

    await first;
    await second;
    io.failRenames = false;
    assert.equal(store.hasPendingRevocations(), false);
    await assert.rejects(() => stat(marker), { code: "ENOENT" }, "No marker is left to block sign-in after a restart");
    const restarted = new RemoteAccessStore({ storePath: () => file });
    assert.equal(restarted.hasPendingRevocations(), false);
    await restarted.createSession(fp, "Mozilla/5.0 (iPad) Safari/604.1");
});

test("#2398: a Sign out all whose marker can't be written reports that its intent won't survive a restart until it's replaced", async (t) => {
    const { file, fp, sessions, marker, io, store } = await failSignOutAllReplacement(t, { markerWriteFails: true });

    await assertSignOutAllPending(store, file, fp, sessions);
    assert.equal(store.hasSignOutAllNotDurable(), true);
    await assert.rejects(() => stat(marker), { code: "ENOENT" });

    io.failRenames = false;
    await store.flushPendingRevocations();
    assert.equal(store.hasSignOutAllNotDurable(), false);
    assert.equal(store.hasPendingRevocations(), false);
    await assertSignedOut(store, file, fp, sessions);
});

test("#2398: a sessions file a crash left empty beside its marker reads as pending until a flush removes the marker", async (t) => {
    const { file, fp } = await writeUnloadedSessions(t);
    const marker = `${file}.sign-out-all`;
    await writeFile(file, "[]");
    await writeFile(marker, "");

    const restarted = new RemoteAccessStore({ storePath: () => file });
    assert.deepEqual(await restarted.listSessions(fp), []);
    assert.equal(restarted.hasPendingRevocations(), true);
    assert.equal(restarted.hasSignOutAllNotDurable(), false);
    assert.equal(restarted.activeStoreReadError()?.code, "remote_session_store_unreadable");
    await assert.rejects(() => restarted.createSession(fp, "Mozilla/5.0 (iPad) Safari/604.1"), isUnreadableStoreError());

    await restarted.flushPendingRevocations();
    assert.equal(restarted.hasPendingRevocations(), false);
    assert.equal(restarted.activeStoreReadError(), undefined);
    await assert.rejects(() => stat(marker), { code: "ENOENT" });
    await restarted.createSession(fp, "Mozilla/5.0 (iPad) Safari/604.1");
});

test("#2398: a Sign out all marker that isn't a regular file makes the sessions file unreadable instead of keeping an intent", async (t) => {
    const { file, fp, sessions } = await writeUnloadedSessions(t);
    await mkdir(`${file}.sign-out-all`);
    const notFile = isUnreadableStoreError("remote_sign_out_all_marker_not_file");

    const store = new RemoteAccessStore({ storePath: () => file });
    for (const { cookieValue } of sessions) {
        assert.equal(await store.authenticate(`wgse_session=${cookieValue}`, fp), undefined);
    }
    assert.ok(notFile(store.activeStoreReadError()), "The read error names the marker as the cause");
    assert.equal(store.hasPendingRevocations(), false, "A marker the app can't have written isn't read as an intent");
    await assert.rejects(() => store.createSession(fp, "Mozilla/5.0 (iPad) Safari/604.1"), notFile);
});

/** Turns remote access on in config.toml with a hash of `password`, as an earlier enable would have. */
async function writeEnabledRemoteConfig(env, password) {
    const passwordHash = await hashRemotePassword(password);
    await mkdir(path.dirname(env.configFile), { recursive: true });
    await writeFile(env.configFile, `[remote_access]\nenabled = true\npassword_hash = "${passwordHash}"\n`);
    return passwordHash;
}

const corruptSessionsFileActions = {
    enable: { enabledBefore: false, body: { action: "enable", password: "enable-over-corrupt" } },
    change_password: { enabledBefore: true, body: { action: "change_password", password: "change-over-corrupt" } },
    disable: { enabledBefore: true, body: { action: "disable" } },
};

for (const [action, { enabledBefore, body }] of Object.entries(corruptSessionsFileActions)) {
    test(`#2377: ${action} with a corrupt remote sessions file replaces it with an empty list and succeeds`, async (t) => {
        const env = await setupServer(t);
        const sessionsFile = path.join(env.tempRoot, "remote-sessions.json");
        if (enabledBefore) await writeEnabledRemoteConfig(env, "password-before-corrupt");
        await writeFile(sessionsFile, "[{\"id\": truncated");
        if (enabledBefore) {
            const before = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
            assert.equal(before.sessionsUnreadable, true, "Settings must be told the sessions file can't be read");
            assert.deepEqual(before.sessions, []);
        }

        const res = await env.desktop("/api/remote-access/config", { body });
        assert.equal(res.status, 200, res.text);
        assert.deepEqual(JSON.parse(await readFile(sessionsFile, "utf8")), []);
        const after = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
        assert.equal(after.sessionsUnreadable, false);
        if (body.password) {
            const login = await env.remote("/api/remote-access/login", { method: "POST", body: { password: body.password } });
            assert.equal(login.status, 200, login.text);
        }
    });
}

test("#2398: Settings shows a Sign out all whose replacement failed as pending until its retry replaces the file", async (t) => {
    const env = await setupServer(t);
    const passwordHash = await writeEnabledRemoteConfig(env, "sign-out-all-intent-pw");
    const sessionsFile = path.join(env.tempRoot, "remote-sessions.json");
    const writer = new RemoteAccessStore({ storePath: () => sessionsFile });
    const { cookieValue } = await writer.createSession(passwordFingerprint(passwordHash), "Mozilla/5.0 (iPhone) Safari/604.1");
    const io = controlStoreFileIo(t, sessionsFile);
    io.failingReadCode = "EACCES";
    io.failRenames = true;
    const signOutAll = () => env.desktop("/api/remote-access/sessions/revoke", { body: { all: true } });

    assert.equal((await signOutAll()).status, 500);
    io.failingReadCode = undefined;
    assert.equal((await env.remote("/api/next/library", { cookie: `wgse_session=${cookieValue}` })).status, 401);
    const pending = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.equal(pending.pendingRevocations, true, "Settings must show the sign-out as pending and offer Sign out all again");
    assert.equal(pending.signOutAllNotDurable, false, "Its marker was written, so it survives a restart");
    assert.deepEqual(pending.sessions, []);

    io.failRenames = false;
    const retried = await signOutAll();
    assert.equal(retried.status, 200, retried.text);
    assert.equal(retried.json().pendingRevocations, false);
    assert.equal(retried.json().signOutAllNotDurable, false);
    assert.equal(retried.json().sessionsUnreadable, false);
    assert.deepEqual(JSON.parse(await readFile(sessionsFile, "utf8")), []);
});

test("#2377: a remote sign-out while the sessions file can't be read fails instead of reporting success", async (t) => {
    const env = await setupServer(t);
    const passwordHash = await writeEnabledRemoteConfig(env, "logout-unreadable-pw");
    const sessionsFile = path.join(env.tempRoot, "remote-sessions.json");
    const writer = new RemoteAccessStore({ storePath: () => sessionsFile });
    const { cookieValue } = await writer.createSession(passwordFingerprint(passwordHash), "Mozilla/5.0 (iPhone) Safari/604.1");
    const io = controlStoreFileIo(t, sessionsFile);
    io.failingReadCode = "EBUSY";
    const logout = (cookie) => env.remote("/api/remote-access/logout", { method: "POST", body: {}, cookie });

    const failed = await logout(`wgse_session=${cookieValue}`);
    assert.equal(failed.status, 500);
    assert.equal(failed.json().code, "remote_session_store_unreadable");
    assert.equal(failed.headers["set-cookie"], undefined, "A failed sign-out must not clear the cookie");
    assert.equal((await logout(undefined)).status, 200, "A request with no session cookie has nothing to sign out");

    io.failingReadCode = undefined;
    const signedOut = await logout(`wgse_session=${cookieValue}`);
    assert.equal(signedOut.status, 200, signedOut.text);
    assert.deepEqual(JSON.parse(await readFile(sessionsFile, "utf8")), []);
});

test("#2377: a remote sign-out whose authentication can't read the sessions file still revokes its session once a reload can", async (t) => {
    const env = await setupServer(t);
    const passwordHash = await writeEnabledRemoteConfig(env, "logout-transient-pw");
    const sessionsFile = path.join(env.tempRoot, "remote-sessions.json");
    const writer = new RemoteAccessStore({ storePath: () => sessionsFile });
    const { cookieValue } = await writer.createSession(passwordFingerprint(passwordHash), "Mozilla/5.0 (iPhone) Safari/604.1");
    const io = controlStoreFileIo(t, sessionsFile);
    // Only authentication's read fails; the sign-out's own reload reads the file.
    io.failNextRead("EBUSY");

    const signedOut = await env.remote("/api/remote-access/logout", { method: "POST", body: {}, cookie: `wgse_session=${cookieValue}` });
    assert.equal(signedOut.status, 200, signedOut.text);
    assert.deepEqual(JSON.parse(await readFile(sessionsFile, "utf8")), [], "A sign-out that succeeds must remove its session");
    const restarted = new RemoteAccessStore({ storePath: () => sessionsFile });
    assert.equal(await restarted.authenticate(`wgse_session=${cookieValue}`, passwordFingerprint(passwordHash)), undefined);
});

test("#2273: startup, bundle-load and workspace-move listener sync waits for the transition mutex, so a stale enabled read can't reopen the listener after disable", async (t) => {
    let env;
    const servers = [];
    const closedServers = new WeakSet();
    let listenCalls = 0;
    const remoteListener = createTestRemoteListener(t, () => env.handler, () => env.port, {
        createHttpServer(requestListener) {
            const server = createServer(requestListener);
            const origListen = server.listen.bind(server);
            server.listen = (...args) => {
                listenCalls += 1;
                return origListen(...args);
            };
            server.once("close", () => {
                closedServers.add(server);
            });
            servers.push(server);
            return server;
        },
    });
    env = await setupServer(t, { remoteListener });
    const enabled = await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "stale-sync-password" } });
    assert.equal(enabled.status, 200);
    const activeServer = servers.at(-1);
    assert.ok(activeServer && activeServer.listening, "Enable must start a listening remote server");
    const listenCallsAfterEnable = listenCalls;

    // The background sync reads enabled:true, then stalls before reaching the listener.
    const origSync = remoteListener.sync.bind(remoteListener);
    const syncCalls = [];
    let syncStartedResolve;
    let releaseSyncResolve;
    const syncStarted = new Promise((resolve) => { syncStartedResolve = resolve; });
    const releaseSync = new Promise((resolve) => { releaseSyncResolve = resolve; });
    let holdNextEnable = true;
    remoteListener.sync = async (opts) => {
        syncCalls.push(opts.enabled);
        if (opts.enabled && holdNextEnable) {
            holdNextEnable = false;
            syncStartedResolve();
            await releaseSync;
        }
        return origSync(opts);
    };
    const backgroundSync = syncRemoteListenerFromConfig(env.context);
    await syncStarted;

    let disableFinished = false;
    const disablePromise = env.desktop("/api/remote-access/config", { body: { action: "disable" } }).then((res) => {
        disableFinished = true;
        return res;
    });
    await new Promise((resolve) => setTimeout(resolve, 40));
    assert.equal(disableFinished, false, "Disable must wait for the background listener sync");

    releaseSyncResolve();
    assert.equal((await backgroundSync).listening, true);
    const disabled = await disablePromise;
    assert.equal(disabled.status, 200);
    assert.equal(disabled.json().remoteListening, false);
    assert.equal(parseToml(await readFile(env.configFile, "utf8")).remote_access.enabled, false);
    assert.equal((await env.desktop("/api/remote-access/status", { method: "GET" })).json().remoteListening, false);

    // Assert listener state directly instead of probing the released port (ECONNREFUSED is flaky on Windows, #2365).
    const listenerStatus = await env.context.remoteListener.status();
    assert.equal(listenerStatus.listening, false, "Context must have no active remote listener after disable");
    assert.equal(listenerStatus.port, undefined);
    assert.equal(activeServer.listening, false, "Closed remote listener server must report listening === false");
    assert.equal(closedServers.has(activeServer), true, "Remote listener server close must complete before disable resolves");
    assert.equal(servers.every((server) => server.listening === false), true);
    assert.equal(listenCalls, listenCallsAfterEnable, "No listen call may happen after disable");
    assert.deepEqual(syncCalls, [true, false]);

    // A later background sync reads the disabled config and keeps the listener stopped.
    assert.equal((await syncRemoteListenerFromConfig(env.context)).listening, false);
    assert.equal((await env.context.remoteListener.status()).listening, false);
    assert.equal(servers.every((server) => server.listening === false), true);
    assert.equal(listenCalls, listenCallsAfterEnable, "Later background sync must not call listen");
    assert.deepEqual(syncCalls, [true, false, false]);
});

test("#2273: when the rollback write fails too, enable and change_password turn remote access off instead of leaving config on with the listener stopped", async (t) => {
    let env;
    const remoteListener = createTestRemoteListener(t, () => env.handler, () => env.port);
    env = await setupServer(t, { remoteListener });
    const configWrites = failRenamesOnto(t, "config.toml");
    const origRevokeAll = env.remoteAccessStore.revokeAll.bind(env.remoteAccessStore);
    let failRevokeThenConfigWrites;
    env.remoteAccessStore.revokeAll = async () => {
        if (failRevokeThenConfigWrites !== undefined) {
            // The new hash is already saved; the next config.toml writes (the rollback) fail.
            configWrites.failNext = failRevokeThenConfigWrites;
            failRevokeThenConfigWrites = undefined;
            throw new Error("simulated revokeAll failure");
        }
        return origRevokeAll();
    };
    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "working-password-1" } })).status, 200);

    // Only the checked rollback fails: change_password falls back to turning remote access off.
    failRevokeThenConfigWrites = 1;
    const changed = await env.desktop("/api/remote-access/config", {
        body: { action: "change_password", password: "failed-change-password" },
    });
    assert.equal(changed.status, 500);
    assert.equal(changed.json().code, "remote_access_rolled_back_off");
    assert.equal(configWrites.failures, 1);
    const tomlAfterChange = parseToml(await readFile(env.configFile, "utf8"));
    assert.equal(tomlAfterChange.remote_access.enabled, false);
    assert.equal(tomlAfterChange.remote_access.password_hash, undefined);
    const statusAfterChange = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.equal(statusAfterChange.enabled, false);
    assert.equal(statusAfterChange.remoteListening, false);

    // Both rollback writes fail: the listener stays stopped and the error says remote access may still be on.
    failRevokeThenConfigWrites = 2;
    const enableAgain = await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "double-failure-pw" } });
    assert.equal(enableAgain.status, 500);
    assert.equal(enableAgain.json().code, "remote_access_rollback_failed");
    assert.equal(configWrites.failures, 3, "Both the checked rollback and the last-resort disable were attempted");
    assert.match(enableAgain.json().error, /config\.toml still has remote access on with the password you just entered/);
    const statusAfterDouble = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.equal(statusAfterDouble.enabled, true);
    assert.equal(statusAfterDouble.remoteListening, false);

    // A bundle load or workspace move syncs from config.toml, which still says on; the listener stays stopped.
    assert.equal((await syncRemoteListenerFromConfig(env.context)).listening, false);
    assert.equal((await env.desktop("/api/remote-access/status", { method: "GET" })).json().remoteListening, false);

    // Only an explicit change in Settings lifts that: a successful enable listens, and later syncs follow config again.
    const reenabled = await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "after-double-failure" } });
    assert.equal(reenabled.status, 200);
    assert.equal(reenabled.json().remoteListening, true);
    assert.equal((await syncRemoteListenerFromConfig(env.context)).listening, true);
});

test("#2273: after a double rollback failure, a wildcard-bound primary refuses remote login and sessions until Settings enables or disables", async (t) => {
    let env;
    const remoteListener = createTestRemoteListener(t, () => env.handler, () => env.port);
    env = await setupServer(t, { remoteListener });
    const lanClient = await createWildcardLanClient(t, env);
    const lanLogin = (password) => lanClient("/api/remote-access/login", { method: "POST", body: { password } });

    const configWrites = failRenamesOnto(t, "config.toml");
    const origRevokeAll = env.remoteAccessStore.revokeAll.bind(env.remoteAccessStore);
    let failRevokeThenConfigWrites;
    env.remoteAccessStore.revokeAll = async () => {
        if (failRevokeThenConfigWrites !== undefined) {
            configWrites.failNext = failRevokeThenConfigWrites;
            failRevokeThenConfigWrites = undefined;
            throw new Error("simulated revokeAll failure");
        }
        return origRevokeAll();
    };
    const failEnableTwice = async (password) => {
        failRevokeThenConfigWrites = 2;
        const failed = await env.desktop("/api/remote-access/config", { body: { action: "enable", password } });
        assert.equal(failed.status, 500);
        assert.equal(failed.json().code, "remote_access_rollback_failed");
        assert.equal(isRemoteAccessSuppressed(env.context), true);
        // config.toml still has remote access on with the password that enable reported as failed.
        return parseToml(await readFile(env.configFile, "utf8")).remote_access.password_hash;
    };

    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "working-password-1" } })).status, 200);
    const signedIn = await lanLogin("working-password-1");
    assert.equal(signedIn.status, 200, "Before suppression the wildcard primary accepts remote sign-in");
    assert.equal((await lanClient("/api/remote-access/status", { cookie: cookiePair(signedIn.headers["set-cookie"]) })).json().authenticated, true);

    const failedHash = await failEnableTwice("double-failure-pw");
    assert.equal(await verifyRemotePassword("double-failure-pw", failedHash), true);
    // Login with the saved password is refused before and regardless of the password check.
    const refusedLogin = await lanLogin("double-failure-pw");
    assert.equal(refusedLogin.status, 403);
    assert.equal(refusedLogin.json().code, "remote_access_suppressed");
    assert.equal(refusedLogin.headers["set-cookie"], undefined);
    // A session that matches the saved password is refused on the primary as well.
    const { cookieValue } = await env.remoteAccessStore.createSession(passwordFingerprint(failedHash), "Android");
    const sessionCookie = `wgse_session=${cookieValue}`;
    for (const target of ["/api/remote-access/status", "/api/next/library"]) {
        const refused = await lanClient(target, { cookie: sessionCookie });
        assert.equal(refused.status, 403, target);
        assert.equal(refused.json().code, "remote_access_suppressed", target);
    }
    // Desktop requests are unaffected.
    const desktopStatus = await env.desktop("/api/remote-access/status", { method: "GET" });
    assert.equal(desktopStatus.status, 200);
    assert.equal(desktopStatus.json().enabled, true);
    assert.equal(desktopStatus.json().remoteListening, false);
    assert.equal((await env.desktop("/api/next/library", { method: "GET" })).status, 200);

    // A successful disable clears suppression.
    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "disable" } })).status, 200);
    assert.equal(isRemoteAccessSuppressed(env.context), false);
    assert.equal((await lanLogin("double-failure-pw")).json().code, "remote_access_disabled");

    // A successful enable clears it too, and the wildcard primary accepts sign-in again.
    await failEnableTwice("second-double-failure");
    assert.equal((await lanLogin("second-double-failure")).json().code, "remote_access_suppressed");
    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "after-suppression" } })).status, 200);
    assert.equal(isRemoteAccessSuppressed(env.context), false);
    const resumed = await lanLogin("after-suppression");
    assert.equal(resumed.status, 200);
    assert.equal((await lanClient("/api/remote-access/status", { cookie: cookiePair(resumed.headers["set-cookie"]) })).json().authenticated, true);
});

test("#2273: a failed rollback leaves a retargeted config.toml symlink alone and only stops the listener", { skip: process.platform === "win32" }, async (t) => {
    let env;
    const remoteListener = createTestRemoteListener(t, () => env.handler, () => env.port);
    env = await setupServer(t, { remoteListener });
    const settingsDir = path.dirname(env.configFile);
    const originalTarget = path.join(settingsDir, "config-original.toml");
    const otherTarget = path.join(settingsDir, "config-other.toml");
    await mkdir(settingsDir, { recursive: true });
    await writeFile(originalTarget, await readFile(env.configFile, "utf8").catch(() => ""));
    await rm(env.configFile, { force: true });
    await symlink(originalTarget, env.configFile);
    const otherHash = await hashRemotePassword("other-settings-file-pw");
    const otherContent = `[remote_access]\nenabled = true\npassword_hash = "${otherHash}"\n`;
    await writeFile(otherTarget, otherContent);

    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "first-target-pw-1" } })).status, 200);
    const origRevokeAll = env.remoteAccessStore.revokeAll.bind(env.remoteAccessStore);
    let retargetOnRevoke = true;
    env.remoteAccessStore.revokeAll = async () => {
        if (retargetOnRevoke) {
            retargetOnRevoke = false;
            // The new hash is saved in the original file; then config.toml is pointed at another file.
            await rm(env.configFile);
            await symlink(otherTarget, env.configFile);
            throw new Error("simulated revokeAll failure");
        }
        return origRevokeAll();
    };

    const changed = await env.desktop("/api/remote-access/config", {
        body: { action: "change_password", password: "stale-target-password" },
    });
    assert.equal(changed.status, 500);
    assert.equal(changed.json().code, "remote_access_rollback_target_changed");
    assert.equal(await readFile(otherTarget, "utf8"), otherContent, "The file config.toml now points at is left alone");
    const original = parseToml(await readFile(originalTarget, "utf8")).remote_access;
    assert.equal(original.enabled, true);
    assert.equal(await verifyRemotePassword("stale-target-password", original.password_hash), true);
    const status = (await env.desktop("/api/remote-access/status", { method: "GET" })).json();
    assert.equal(status.remoteListening, false);
    // The other file says on, but the listener stays stopped until an explicit change in Settings.
    assert.equal((await syncRemoteListenerFromConfig(env.context)).listening, false);
});

/**
 * Fails enable's revokeAll once, after its new hash is saved. Before the checked rollback write, `beforeRollback`
 * runs; or, when `atLockedDisable` is set, the checked rollback's rename fails with EIO and `atLockedDisable` runs as
 * the last-resort disable write takes the settings lock, after its pre-check passed. Each returns an undo callback.
 */
function staleDuringFailedRollback(t, env, { beforeRollback, atLockedDisable }) {
    const require = createRequire(import.meta.url);
    const fsPromises = require("node:fs/promises");
    const { open: originalOpen, rename: originalRename } = fsPromises;
    let stage = "idle";
    const undo = [];
    fsPromises.rename = async (from, to) => {
        if (stage === "fail-rollback-rename" && String(to).endsWith(".toml")) {
            stage = "inject-at-lock";
            throw Object.assign(new Error(`EIO: i/o error, rename '${from}'`), { code: "EIO" });
        }
        return originalRename(from, to);
    };
    fsPromises.open = async (file, ...rest) => {
        if (stage === "inject-at-lock" && String(file).endsWith(".toml.lock")) {
            stage = "done";
            undo.push(await atLockedDisable());
        }
        return originalOpen(file, ...rest);
    };
    syncBuiltinESMExports();
    const origRevokeAll = env.remoteAccessStore.revokeAll.bind(env.remoteAccessStore);
    env.remoteAccessStore.revokeAll = async () => {
        if (stage !== "armed") return origRevokeAll();
        if (beforeRollback) {
            stage = "done";
            undo.push(await beforeRollback());
        } else {
            stage = "fail-rollback-rename";
        }
        throw new Error("simulated revokeAll failure");
    };
    const restore = () => {
        for (const step of undo.splice(0).reverse()) step();
        fsPromises.open = originalOpen;
        fsPromises.rename = originalRename;
        syncBuiltinESMExports();
    };
    t.after(restore);
    return {
        arm() { stage = "armed"; },
        get injected() { return stage === "done"; },
        restore,
    };
}

const staleSettingsTargetInjections = {
    workspaceMoveStale: (env) => {
        env.context.workspaceMoveRevision = "moved-meanwhile";
        return () => { delete env.context.workspaceMoveRevision; };
    },
    setupBundleChanged: (env) => {
        const generation = env.context.bundleGeneration;
        env.context.bundleGeneration = (generation ?? 0) + 1;
        return () => { env.context.bundleGeneration = generation; };
    },
};

async function failChangePasswordRollback(env, injection, savedFile = env.configFile) {
    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "first-password-1" } })).status, 200);
    injection.arm();
    const failed = await env.desktop("/api/remote-access/config", { body: { action: "change_password", password: "unsaved-password" } });
    assert.equal(injection.injected, true);
    injection.restore();
    assert.equal(failed.status, 500);
    assert.equal(isRemoteAccessSuppressed(env.context), true);
    const saved = parseToml(await readFile(savedFile, "utf8")).remote_access;
    assert.equal(saved.enabled, true, "Nothing turned remote access off");
    assert.equal(await verifyRemotePassword("unsaved-password", saved.password_hash), true);
    return failed.json();
}

test("#2334: a failed rollback reports a stale settings target in the pre-check as target changed, and other pre-check failures as rollback failed", async (t) => {
    const cases = [
        ...Object.entries(staleSettingsTargetInjections).map(([name, inject]) => ({
            name,
            beforeRollback: inject,
            code: "remote_access_rollback_target_changed",
        })),
        {
            name: "EACCES resolving config.toml",
            beforeRollback: () => {
                const require = createRequire(import.meta.url);
                const fsPromises = require("node:fs/promises");
                const originalRealpath = fsPromises.realpath;
                fsPromises.realpath = async (target, ...rest) => {
                    if (path.basename(String(target)) === "config.toml") {
                        throw Object.assign(new Error(`EACCES: permission denied, realpath '${target}'`), { code: "EACCES" });
                    }
                    return originalRealpath(target, ...rest);
                };
                syncBuiltinESMExports();
                return () => {
                    fsPromises.realpath = originalRealpath;
                    syncBuiltinESMExports();
                };
            },
            code: "remote_access_rollback_failed",
        },
    ];
    for (const { name, beforeRollback, code } of cases) {
        await t.test(name, async (t) => {
            const env = await setupServer(t);
            const injection = staleDuringFailedRollback(t, env, { beforeRollback: () => beforeRollback(env) });
            const failed = await failChangePasswordRollback(env, injection);
            assert.equal(failed.code, code);
            assert.match(failed.error, /Turn remote access off/);
        });
    }
});

/** Points config.toml at config-original.toml, then at another file once the disable write holds the lock. */
async function retargetConfigSymlinkAtLock(env) {
    const settingsDir = path.dirname(env.configFile);
    const originalTarget = path.join(settingsDir, "config-original.toml");
    const otherTarget = path.join(settingsDir, "config-other.toml");
    await mkdir(settingsDir, { recursive: true });
    await writeFile(originalTarget, "");
    await writeFile(otherTarget, "[remote_access]\nenabled = false\n");
    await rm(env.configFile, { force: true });
    await symlink(originalTarget, env.configFile);
    const inject = async () => {
        await rm(env.configFile);
        await symlink(otherTarget, env.configFile);
        return () => {};
    };
    return { inject, savedFile: originalTarget };
}

test("#2334: a stale settings target seen by the locked disable write after a passing pre-check reports target changed", async (t) => {
    const cases = [
        ...Object.entries(staleSettingsTargetInjections).map(([name, inject]) => ({
            name,
            prepare: async (env) => ({ inject: () => inject(env), savedFile: env.configFile }),
        })),
        { name: "settings_target_changed", prepare: retargetConfigSymlinkAtLock, skip: process.platform === "win32" },
    ];
    for (const { name, prepare, skip } of cases) {
        await t.test(name, { skip }, async (t) => {
            const env = await setupServer(t);
            const { inject, savedFile } = await prepare(env);
            const injection = staleDuringFailedRollback(t, env, { atLockedDisable: inject });
            const failed = await failChangePasswordRollback(env, injection, savedFile);
            assert.equal(failed.code, "remote_access_rollback_target_changed");
            assert.match(failed.error, /remote listener is stopped/);
        });
    }
});

test("#2273: the remote person photo route forwards only the v query parameter", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "photo-query-password" } });
    const login = await env.remote("/api/remote-access/login", { method: "POST", body: { password: "photo-query-password" } });
    const cookie = cookiePair(login.headers["set-cookie"]);
    const photo = `/api/next/people/${env.personId}/photo`;
    env.upstreamRequests.length = 0;
    assert.equal((await env.remote(`${photo}?v=3&size=full&v=4&include_unlisted=1`, { cookie })).status, 200);
    assert.equal((await env.remote(`${photo}?size=full`, { cookie })).status, 200);
    assert.equal((await env.remote(`${photo}?v=a%26b`, { method: "HEAD", cookie })).status, 200);
    assert.deepEqual(env.upstreamRequests, [
        `GET /v1/library/people/${env.personId}/photo?v=3`,
        `GET /v1/library/people/${env.personId}/photo`,
        `HEAD /v1/library/people/${env.personId}/photo?v=a%26b`,
    ]);
});

test("#2218: the remote person photo route forwards allowlisted thumbnail sizes and enforces read-only access", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "photo-thumb-password" } });
    const login = await env.remote("/api/remote-access/login", { method: "POST", body: { password: "photo-thumb-password" } });
    const cookie = cookiePair(login.headers["set-cookie"]);
    const photo = `/api/next/people/${env.personId}/photo`;

    // Unauthenticated thumbnail requests are rejected just like full photo requests.
    assert.equal((await env.remote(`${photo}?size=64`)).status, 401);

    // Remote POST/DELETE with thumbnail size remain refused with 403 just like the full photo route.
    assert.equal((await env.remote(`${photo}?size=64`, { method: "POST", cookie, body: env.photoPng, headers: { "content-type": "image/png" } })).status, 403);
    assert.equal((await env.remote(`${photo}?size=64`, { method: "DELETE", cookie })).status, 403);

    env.upstreamRequests.length = 0;
    assert.equal((await env.remote(`${photo}?size=64&v=3&include_unlisted=1`, { cookie })).status, 200);
    assert.equal((await env.remote(`${photo}?size=256`, { method: "HEAD", cookie })).status, 200);
    assert.equal((await env.remote(`${photo}?size=128&v=5`, { cookie })).status, 200);
    assert.deepEqual(env.upstreamRequests, [
        `GET /v1/library/people/${env.personId}/photo?v=3&size=64`,
        `HEAD /v1/library/people/${env.personId}/photo?size=256`,
        `GET /v1/library/people/${env.personId}/photo?v=5`,
    ]);
});

test("#2273: remote requests paused in authenticate() or login verifyPassword() are refused when suppression starts mid-wait", async (t) => {
    let env;
    const configWrites = failRenamesOnto(t, "config.toml");
    const baseListener = createTestRemoteListener(t, () => env.handler, () => env.port);
    let failNextEnableSync = false;
    let rollbackWriteFailures = 2;
    const remoteListener = {
        ...baseListener,
        async sync(options) {
            if (options.enabled && failNextEnableSync) {
                failNextEnableSync = false;
                configWrites.failNext = rollbackWriteFailures;
                throw new Error("simulated listener bind failure before revokeAll");
            }
            return baseListener.sync(options);
        },
    };
    let verifyPaused;
    let verifyPausedPromise = new Promise((resolve) => { verifyPaused = resolve; });
    let releaseVerify;
    let releaseVerifyPromise = new Promise((resolve) => { releaseVerify = resolve; });
    let pauseNextVerify = false;
    env = await setupServer(t, {
        remoteListener,
        remoteAccessCrypto: {
            hashPassword: hashRemotePassword,
            async verifyPassword(password, storedHash) {
                const valid = await verifyRemotePassword(password, storedHash);
                if (pauseNextVerify) {
                    pauseNextVerify = false;
                    verifyPaused();
                    await releaseVerifyPromise;
                }
                return valid;
            },
        },
    });
    const lanClient = await createWildcardLanClient(t, env);

    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "working-password-1" } })).status, 200);
    const signedIn = await lanClient("/api/remote-access/login", { method: "POST", body: { password: "working-password-1" } });
    assert.equal(signedIn.status, 200);
    const sessionCookie = cookiePair(signedIn.headers["set-cookie"]);

    // Pause authenticate() after it resolves the session (simulating a slow last-seen write).
    const origAuthenticate = env.remoteAccessStore.authenticate.bind(env.remoteAccessStore);
    let authPaused;
    let authPausedPromise = new Promise((resolve) => { authPaused = resolve; });
    let releaseAuth;
    let releaseAuthPromise = new Promise((resolve) => { releaseAuth = resolve; });
    let pauseNextAuth = true;
    env.remoteAccessStore.authenticate = async (...args) => {
        const session = await origAuthenticate(...args);
        if (pauseNextAuth) {
            pauseNextAuth = false;
            assert.ok(session, "Session was still valid before suppression started");
            authPaused();
            await releaseAuthPromise;
        }
        return session;
    };

    env.upstreamRequests.length = 0;
    const streamRequest = lanClient("/api/next/jobs/qc1/events", { cookie: sessionCookie });
    await authPausedPromise;

    pauseNextVerify = true;
    const loginRequest = lanClient("/api/remote-access/login", { method: "POST", body: { password: "working-password-1" } });
    await verifyPausedPromise;

    // While both awaits are paused, a listener sync failure + double rollback write failure starts suppression
    // before revokeAll() runs, so the session stays in memory while active responses are closed.
    failNextEnableSync = true;
    const failed = await env.desktop("/api/remote-access/config", {
        body: { action: "change_password", password: "failed-change-pw" },
    });
    assert.equal(failed.status, 500);
    assert.equal(failed.json().code, "remote_access_rollback_failed");
    assert.equal(isRemoteAccessSuppressed(env.context), true);

    releaseAuth();
    releaseVerify();
    const [refusedStream, refusedLogin] = await Promise.all([streamRequest, loginRequest]);
    assert.equal(refusedStream.status, 403);
    assert.equal(refusedStream.json().code, "remote_access_suppressed");
    assert.equal(env.sseClients.size, 0);
    assert.deepEqual(env.upstreamRequests, []);

    assert.equal(refusedLogin.status, 403);
    assert.equal(refusedLogin.json().code, "remote_access_suppressed");
    assert.equal(refusedLogin.headers["set-cookie"], undefined);

    // Only the checked rollback fails, so the fallback turns remote access off. Requests paused with the earlier
    // enabled config stay refused: suppression stays on until Settings changes remote access again.
    assert.equal((await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "working-password-2" } })).status, 200);
    const signedInAgain = await lanClient("/api/remote-access/login", { method: "POST", body: { password: "working-password-2" } });
    assert.equal(signedInAgain.status, 200);
    authPausedPromise = new Promise((resolve) => { authPaused = resolve; });
    releaseAuthPromise = new Promise((resolve) => { releaseAuth = resolve; });
    verifyPausedPromise = new Promise((resolve) => { verifyPaused = resolve; });
    releaseVerifyPromise = new Promise((resolve) => { releaseVerify = resolve; });
    pauseNextAuth = true;
    const pausedStream = lanClient("/api/next/jobs/qc1/events", { cookie: cookiePair(signedInAgain.headers["set-cookie"]) });
    await authPausedPromise;
    pauseNextVerify = true;
    const pausedLogin = lanClient("/api/remote-access/login", { method: "POST", body: { password: "working-password-2" } });
    await verifyPausedPromise;

    rollbackWriteFailures = 1;
    failNextEnableSync = true;
    const turnedOff = await env.desktop("/api/remote-access/config", {
        body: { action: "change_password", password: "failed-change-pw-2" },
    });
    assert.equal(turnedOff.status, 500);
    assert.equal(turnedOff.json().code, "remote_access_rolled_back_off");
    assert.equal(parseToml(await readFile(env.configFile, "utf8")).remote_access.enabled, false);
    assert.equal(isRemoteAccessSuppressed(env.context), true);

    releaseAuth();
    releaseVerify();
    const [refusedPausedStream, refusedPausedLogin] = await Promise.all([pausedStream, pausedLogin]);
    assert.equal(refusedPausedStream.status, 403);
    assert.equal(refusedPausedStream.json().code, "remote_access_suppressed");
    assert.equal(env.sseClients.size, 0);
    assert.deepEqual(env.upstreamRequests, []);
    assert.equal(refusedPausedLogin.status, 403);
    assert.equal(refusedPausedLogin.json().code, "remote_access_suppressed");
    assert.equal(refusedPausedLogin.headers["set-cookie"], undefined);
});

test("#2647: port-agnostic wgse_session cookie on 127.0.0.1 never locks out local desktop Web UI while remote listener keeps all protections", async (t) => {
    let desktopPort = 0;
    let env;
    const remoteListener = createTestRemoteListener(t, () => env.handler, () => desktopPort);
    env = await setupServer(t, { remoteListener });
    desktopPort = env.port;
    await writeFile(path.join(env.tempRoot, "styles.css"), "body { color: black; }\n");

    // Enable Remote Access (starts dedicated remote listener on a separate port).
    const enableRes = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "loopback-cookie-test-pw" },
    });
    assert.equal(enableRes.status, 200);
    const remotePort = enableRes.json().remotePort;
    assert.ok(remotePort > 0 && remotePort !== desktopPort);
    const remoteBase = `http://127.0.0.1:${remotePort}`;

    // Sign in from the same machine via http://127.0.0.1:<remotePort> — sets a port-agnostic wgse_session cookie.
    const loginRes = await rawRequest(remoteBase, "/api/remote-access/login", {
        method: "POST",
        body: { password: "loopback-cookie-test-pw" },
        headers: { "content-type": "application/json", origin: remoteBase },
    });
    assert.equal(loginRes.status, 200);
    const sessionCookie = cookiePair(loginRes.headers["set-cookie"]);
    assert.ok(sessionCookie?.startsWith("wgse_session="));

    // Remote listener enforces remote-mode HTML, session auth, CSRF/Origin, and blocks desktop-only routes.
    const remoteNext = await rawRequest(remoteBase, "/next/", { headers: { cookie: sessionCookie } });
    assert.equal(remoteNext.status, 200);
    assert.ok(!remoteNext.text.includes(apiToken), "Remote listener must never embed apiToken");
    assert.ok(remoteNext.text.includes('<meta name="wgse-remote-access" content="1">'));
    assert.equal((await rawRequest(remoteBase, "/classic/", { headers: { cookie: sessionCookie } })).status, 403);
    assert.equal((await rawRequest(remoteBase, "/api/next/library")).status, 401);
    assert.equal((await rawRequest(remoteBase, "/api/next/library", { headers: { cookie: sessionCookie } })).status, 200);
    assert.equal((await rawRequest(remoteBase, "/api/remote-access/config", {
        method: "POST",
        body: { action: "disable" },
        headers: { cookie: sessionCookie, "content-type": "application/json", origin: remoteBase },
    })).status, 403);
    assert.equal((await rawRequest(remoteBase, "/api/remote-access/logout", {
        method: "POST",
        body: {},
        headers: { cookie: sessionCookie, "content-type": "application/json", origin: "http://evil.example" },
    })).status, 403);

    // While Remote Access is ENABLED, local desktop Web UI on 127.0.0.1:<desktopPort> receives the
    // port-agnostic wgse_session cookie from the browser and must stay in full desktop mode.
    for (const target of ["/next/", "/classic/", "/viewer"]) {
        const res = await rawRequest(env.baseURL, target, { headers: { cookie: sessionCookie } });
        assert.equal(res.status, 200, `Desktop ${target} must succeed with wgse_session while remote access is enabled`);
        assert.ok(res.text.includes(`<meta name="gfc-api-token" content="${apiToken}">`), `Desktop ${target} must include apiToken`);
        assert.ok(!res.text.includes('<meta name="wgse-remote-access" content="1">'));
    }
    const desktopStatus = await env.desktop("/api/remote-access/status", {
        method: "GET",
        headers: { cookie: sessionCookie },
    });
    assert.equal(desktopStatus.status, 200);
    assert.equal(desktopStatus.json().remote, false);
    // Desktop API endpoints without x-gfc-token are still unauthorized (never authenticated via wgse_session).
    assert.equal((await rawRequest(env.baseURL, "/api/next/library", { headers: { cookie: sessionCookie } })).status, 401);
    // Desktop file downloads with a wgse_file navigation grant still succeed alongside wgse_session.
    const downloadPath = `/api/next/files/library/${env.libraryId}/download`;
    const prep = await rawRequest(env.baseURL, downloadPath, {
        method: "POST",
        headers: {
            "x-gfc-token": apiToken,
            "content-type": "application/json",
            cookie: sessionCookie,
        },
    });
    assert.equal(prep.status, 200);
    const fileGrant = cookiePair(prep.headers["set-cookie"]);
    const downloaded = await rawRequest(env.baseURL, downloadPath, {
        headers: { cookie: `${sessionCookie}; ${fileGrant}` },
    });
    assert.equal(downloaded.status, 200);
    assert.equal(downloaded.text, "vcf-binary-payload-bytes");

    // Disable Remote Access: the browser still carries the stale wgse_session cookie for 30 days.
    // The local desktop Web UI must NEVER lock out with 403 remote_access_disabled / desktop_only!
    const disableRes = await env.desktop("/api/remote-access/config", {
        body: { action: "disable" },
        headers: { cookie: sessionCookie },
    });
    assert.equal(disableRes.status, 200);

    const rootRes = await rawRequest(env.baseURL, "/", { headers: { cookie: sessionCookie } });
    assert.equal(rootRes.status, 302);
    assert.equal(rootRes.headers.location, "/next/");
    const signInRedirect = await rawRequest(env.baseURL, "/sign-in", { headers: { cookie: sessionCookie } });
    assert.equal(signInRedirect.status, 302);
    assert.equal(signInRedirect.headers.location, "/");
    for (const target of ["/next/", "/classic/", "/viewer"]) {
        const res = await rawRequest(env.baseURL, target, { headers: { cookie: sessionCookie } });
        assert.equal(res.status, 200, `Desktop ${target} must not lock out with stale wgse_session after disable`);
        assert.ok(res.text.includes(`<meta name="gfc-api-token" content="${apiToken}">`));
    }
    for (const asset of ["/next/assets/app.js", "/styles.css"]) {
        const res = await rawRequest(env.baseURL, asset, { headers: { cookie: sessionCookie } });
        assert.equal(res.status, 200, `Desktop asset ${asset} must not lock out with stale wgse_session`);
    }

    // Direct unit check on request-guard helpers: loopback desktop ignores wgse_session;
    // remote-listener and forwarded requests never qualify as desktop.
    const desktopReq = {
        socket: { remoteAddress: "127.0.0.1", localAddress: "127.0.0.1", localPort: desktopPort },
        headers: { host: `127.0.0.1:${desktopPort}`, cookie: sessionCookie },
    };
    assert.equal(isLocalDesktopRequest(desktopReq), true);
    assert.equal(isTrustedDesktopRequest(desktopReq), true);
    const remoteListenerReq = {
        socket: { remoteAddress: "127.0.0.1", localAddress: "127.0.0.1", localPort: remotePort },
        headers: { host: `127.0.0.1:${remotePort}`, cookie: sessionCookie },
    };
    markRemoteListenerRequest(remoteListenerReq);
    assert.equal(isLocalDesktopRequest(remoteListenerReq), false);
    assert.equal(isTrustedDesktopRequest(remoteListenerReq), false);
    const forwardedReq = {
        socket: { remoteAddress: "127.0.0.1", localAddress: "127.0.0.1", localPort: desktopPort },
        headers: { host: `127.0.0.1:${desktopPort}`, cookie: sessionCookie, "x-forwarded-proto": "https" },
    };
    assert.equal(isLocalDesktopRequest(forwardedReq), false);
    assert.equal(isTrustedDesktopRequest(forwardedReq), false);
});

test("#2647: POST /api/remote-access/logout on the desktop port revokes the remote session and closes its streams", async (t) => {
    let desktopPort = 0;
    let env;
    const remoteListener = createTestRemoteListener(t, () => env.handler, () => desktopPort);
    env = await setupServer(t, { remoteListener });
    desktopPort = env.port;

    const enableRes = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "desktop-logout-pw" },
    });
    assert.equal(enableRes.status, 200);
    const remotePort = enableRes.json().remotePort;
    assert.ok(remotePort > 0 && remotePort !== desktopPort);
    const remoteBase = `http://127.0.0.1:${remotePort}`;
    const remoteHost = `127.0.0.1:${remotePort}`;

    const signInRemote = async () => {
        const res = await rawRequest(remoteBase, "/api/remote-access/login", {
            method: "POST",
            body: { password: "desktop-logout-pw" },
            headers: { "content-type": "application/json", origin: remoteBase },
        });
        assert.equal(res.status, 200);
        const cookie = cookiePair(res.headers["set-cookie"]);
        assert.ok(cookie?.startsWith("wgse_session="));
        return cookie;
    };

    // 1. Public desktop-port logout (cookie only, no x-gfc-token) revokes the session and closes its stream.
    const cookieA = await signInRemote();
    assert.equal((await rawRequest(remoteBase, "/api/next/library", { headers: { cookie: cookieA } })).status, 200);
    // Other desktop routes still never treat wgse_session as authorization.
    assert.equal((await rawRequest(env.baseURL, "/api/next/library", { headers: { cookie: cookieA } })).status, 401);
    const sseA = await openRemoteStream(remoteBase, remoteHost, "/api/next/jobs/qc1/events", cookieA);
    t.after(() => sseA.close());

    const logoutA = await rawRequest(env.baseURL, "/api/remote-access/logout", {
        method: "POST",
        body: {},
        headers: {
            cookie: cookieA,
            "content-type": "application/json",
            origin: env.baseURL,
        },
    });
    assert.equal(logoutA.status, 200);
    assert.match(String(logoutA.headers["set-cookie"]), /wgse_session=;.*Max-Age=0/);
    await waitClosed(sseA, "remote SSE stream after desktop-port logout");
    assert.equal(
        (await rawRequest(remoteBase, "/api/next/library", { headers: { cookie: cookieA } })).status,
        401,
        "Remote listener must reject the original cookie after desktop-port logout",
    );
    const remoteStatusA = await rawRequest(remoteBase, "/api/remote-access/status", { headers: { cookie: cookieA } });
    assert.equal(remoteStatusA.status, 200);
    assert.equal(remoteStatusA.json().authenticated, false);
    const desktopStatusA = await env.desktop("/api/remote-access/status", { method: "GET" });
    assert.deepEqual(desktopStatusA.json().sessions, []);

    // 2. Desktop-token logout (with x-gfc-token and port-shared wgse_session cookie) also revokes the session.
    const cookieB = await signInRemote();
    const sseB = await openRemoteStream(remoteBase, remoteHost, "/api/next/jobs/qc1/events", cookieB);
    t.after(() => sseB.close());

    const logoutB = await env.desktop("/api/remote-access/logout", {
        body: {},
        headers: { cookie: cookieB },
    });
    assert.equal(logoutB.status, 200);
    assert.match(String(logoutB.headers["set-cookie"]), /wgse_session=;.*Max-Age=0/);
    await waitClosed(sseB, "remote SSE stream after desktop-token logout");
    assert.equal(
        (await rawRequest(remoteBase, "/api/next/library", { headers: { cookie: cookieB } })).status,
        401,
        "Remote listener must reject the original cookie after desktop-token logout",
    );
    const desktopStatusB = await env.desktop("/api/remote-access/status", { method: "GET" });
    assert.deepEqual(desktopStatusB.json().sessions, []);
});

test("#2646: remote GET /api/next/jobs, /api/next/jobs/:id, and /events project allowlisted fields with generic messages and reject unexpected content types", async (t) => {
    const tempRoot = await mkdtemp(path.join(tmpdir(), "wgse-remote-job-redact-"));
    for (const [key, value] of Object.entries(dataEnvironment(tempRoot))) {
        const original = process.env[key];
        process.env[key] = value;
        t.after(() => {
            if (original === undefined) delete process.env[key];
            else process.env[key] = original;
        });
    }
    t.after(() => rm(tempRoot, { force: true, recursive: true }));

    const singleSlashPath = "/sample.bam";
    const spacedPath = "/Genome Data/cohort/sample.bam";
    const posixPath = "/srv/private-genomes/cohort/sample.bam";
    const linuxPath = "/opt/secret-workspace/ref/hs38.fa";
    const winPath = "D:\\Genomics Data\\cohort\\sample.vcf.gz";
    const uncPath = "\\\\server\\genomics\\restricted\\cohort.cram";
    const manifestPath = "/srv/private-genomes/cohort/sample.manifest.json";
    const indexPath = "/srv/private-genomes/cohort/sample.vcf.gz.tbi";
    const refLibraryPath = "/srv/wgsextract/reference/genomes";
    const forbiddenSubstrings = [
        singleSlashPath,
        "/Genome Data",
        "Genome Data",
        "/srv/private-genomes",
        "private-genomes",
        "/opt/secret-workspace",
        "secret-workspace",
        "D:\\Genomics Data",
        "\\\\server\\genomics",
        refLibraryPath,
        manifestPath,
        indexPath,
    ];

    const cliToken = "fake-cli-token-2646";
    const leakyJobList = {
        jobs: [
            {
                id: "leak1",
                op: "call/small",
                kind: "job",
                status: "failed",
                created: "2026-12-06T00:00:00Z",
                supports_step_resume: true,
                output_count: 1,
                warning_count: 1,
                reference_download: { code: "hs38", library: refLibraryPath },
                inputs: { paths: [posixPath, singleSlashPath, spacedPath], sample_selected: false },
                analysis_key: `key:${posixPath}`,
                origin: { surface: "tools", people: ["Alice"] },
                progress: {
                    stage: "calling",
                    fraction: 0.5,
                    message: `Cannot open ${singleSlashPath} or ${spacedPath} and '${winPath}'`,
                },
                error: {
                    kind: "failure",
                    code: "input_unreadable",
                    message: `Cannot open ${singleSlashPath} or ${spacedPath} (${uncPath})`,
                    repair_op: "reads/index",
                    repair: { op: "reads/index", path: posixPath, params: { input: posixPath } },
                },
                failure: { reason: "input_unreadable", tools: ["samtools", `/usr/bin/samtools`] },
            },
        ],
    };
    const leakyJobDetail = {
        id: "leak1",
        op: "call/small",
        kind: "job",
        status: "failed",
        created: "2026-12-06T00:00:00Z",
        finished: "2026-12-06T00:05:00Z",
        exit_code: 1,
        params: { input: spacedPath, ref: linuxPath },
        inputs: { paths: [posixPath, singleSlashPath], sample_selected: false },
        invocation: { argv: ["wgsextract", "call", "small", spacedPath], shell: "posix", command: `wgsextract ${spacedPath}` },
        origin: { surface: "tools", people: ["Alice"], position: 1, total: 1 },
        progress: {
            stage: "calling",
            fraction: 0.75,
            message: `Cannot open ${singleSlashPath} while aligning ${spacedPath}`,
        },
        error: {
            kind: "failure",
            code: "input_unreadable",
            message: `Cannot open ${singleSlashPath} or ${spacedPath} with '${winPath}'`,
            repair_op: "reads/index",
            repair: { op: "reads/index", path: posixPath, params: { input: posixPath } },
        },
        failure: { reason: "input_unreadable", tools: ["bcftools"] },
        result: {
            schema: "wgsextract.result/1",
            command: "call small",
            status: "failed",
            exit_code: 1,
            manifest: manifestPath,
            provenance: { reference: { path: linuxPath } },
            run: { id: "r1", working_dir: "/srv/private-genomes" },
            inputs: [
                { path: posixPath, canonical_path: posixPath, index: `${posixPath}.bai`, role: "input", kind: "bam" },
            ],
            outputs: [
                {
                    path: winPath,
                    canonical_path: posixPath,
                    index: indexPath,
                    role: "variants",
                    kind: "vcf",
                    exists: true,
                    size_bytes: 1234,
                    label: `Cannot open ${singleSlashPath} exported from ${spacedPath}`,
                    metrics: { format: "vcf.gz", source_path: posixPath, variants: 42 },
                    artifact: {
                        origin: "this_run",
                        retained: true,
                        index: { path: indexPath, state: "ready" },
                        sources: [{ path: posixPath, role: "input" }],
                        called_from: [{ path: uncPath, role: "reads" }],
                    },
                },
            ],
            resources: [
                { role: "reference", path: linuxPath, canonical_path: linuxPath },
            ],
            metrics: {
                haplogroup: "R-M269",
                autosomal_called: 650000,
                reference_path: linuxPath,
                note: `Cannot open ${singleSlashPath} against ${spacedPath}`,
                [spacedPath]: 1,
            },
            warnings: [
                {
                    code: "missing_index",
                    kind: "warning",
                    message: `Cannot open ${singleSlashPath}; skipped ${spacedPath} and ${uncPath}`,
                    path: posixPath,
                    repair: { op: "reads/index", path: posixPath, params: {} },
                },
            ],
            error: {
                kind: "failure",
                code: "input_unreadable",
                message: `Cannot open ${singleSlashPath} (${spacedPath})`,
                repair: { op: "reads/index", path: posixPath, params: {} },
            },
            details: {
                tree: { name: "YFull", version: "12.01" },
                predictions: [{ Hg: "R-M269", Valid_markers: 42, raw_path: spacedPath }],
                [spacedPath]: "ok",
                [singleSlashPath]: { count: 1 },
                output_dir: "/srv/private-genomes",
                source: posixPath,
                note: `Cannot open ${singleSlashPath} derived from ${spacedPath}`,
                verification: { source_path: posixPath },
            },
        },
    };

    const upstream = createServer((req, res) => {
        if (req.headers.authorization !== `Bearer ${cliToken}`) {
            res.writeHead(401).end();
            return;
        }
        if (req.url?.startsWith("/v1/jobs/leak1/events")) {
            res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store" });
            res.end(
                `: upstream comment leaking ${spacedPath}\n`
                + `event: progress\nid: 1\ndata: ${JSON.stringify({
                    seq: 1,
                    type: "progress",
                    time: "2026-12-06T00:01:00Z",
                    stage: "calling",
                    fraction: 0.4,
                    message: `Cannot open ${singleSlashPath} and ${spacedPath} and ${uncPath}`,
                })}\n\n`,
            );
            return;
        }
        if (req.url?.startsWith("/v1/jobs/unexpected-ct")) {
            res.writeHead(200, { "content-type": "text/plain; charset=utf-8" });
            res.end(`Cannot open ${singleSlashPath} at ${spacedPath}`);
            return;
        }
        res.setHeader("content-type", "application/json");
        if (req.url?.startsWith("/v1/jobs?detail=1")) {
            res.end(JSON.stringify(leakyJobList));
            return;
        }
        if (req.url?.startsWith("/v1/jobs/leak1")) {
            res.end(JSON.stringify(leakyJobDetail));
            return;
        }
        res.writeHead(404).end(JSON.stringify({
            error: {
                code: "unknown_job",
                message: `Cannot open ${singleSlashPath} or ${spacedPath}`,
            },
        }));
    }).listen(0, "127.0.0.1");
    await once(upstream, "listening");
    t.after(() => {
        upstream.closeAllConnections();
        return new Promise((resolve) => upstream.close(resolve));
    });

    const upstreamAddress = {
        url: `http://127.0.0.1:${upstream.address().port}/v1`,
        token: cliToken,
        concurrentJobEvents: true,
    };
    const remoteAccessStore = new RemoteAccessStore({
        storePath: () => path.join(tempRoot, "remote-sessions.json"),
    });
    const manifest = wgsManifest();
    const context = {
        addDevReloadClient() {},
        apiToken,
        appVersion: "1.2.3",
        bundleRoot: tempRoot,
        defaultLocale: "en",
        distRoot: tempRoot,
        dynamicActions: new Map(),
        enableDevReload: false,
        hostnames: ["phone.test"],
        jobServer: { activeAddress: () => upstreamAddress, address: async () => upstreamAddress },
        localizedBundleLoader: { async load() { return { manifest, labels: {} }; } },
        async loadBundle() { return {}; },
        async moveWorkspace() {},
        manifest,
        maxBodyBytes: 1_048_576,
        remoteAccessStore,
        repoRoot: path.resolve(".."),
        userConfigPath: path.join(tempRoot, "config.toml"),
    };
    const server = createServer(createRequestHandler(context)).listen(0, "127.0.0.1");
    await once(server, "listening");
    t.after(() => {
        server.closeAllConnections();
        return new Promise((resolve) => server.close(resolve));
    });
    const baseURL = `http://127.0.0.1:${server.address().port}`;
    const remoteHost = `phone.test:${server.address().port}`;

    await rawRequest(baseURL, "/api/remote-access/config", {
        method: "POST",
        headers: { "content-type": "application/json", "x-gfc-token": apiToken },
        body: { action: "enable", password: "redaction-password-1" },
    });
    const login = await rawRequest(baseURL, "/api/remote-access/login", {
        method: "POST",
        headers: { host: remoteHost, origin: `http://${remoteHost}`, "content-type": "application/json" },
        body: { password: "redaction-password-1" },
    });
    assert.equal(login.status, 200);
    const cookie = cookiePair(login.headers["set-cookie"]);

    // 1. Remote GET /api/next/jobs (list): zero host path strings anywhere in serialized JSON.
    const remoteList = await rawRequest(baseURL, "/api/next/jobs", {
        headers: { host: remoteHost, cookie },
    });
    assert.equal(remoteList.status, 200);
    for (const secret of forbiddenSubstrings) {
        assert.ok(!remoteList.text.includes(secret), `Remote /api/next/jobs leaked ${secret}: ${remoteList.text}`);
    }
    const listItem = remoteList.json().jobs[0];
    assert.equal(listItem.id, "leak1");
    assert.deepEqual(listItem.reference_download, { code: "hs38" });
    assert.equal(listItem.inputs, undefined);
    assert.equal(listItem.analysis_key, undefined);
    assert.equal(listItem.progress.message, undefined);
    assert.equal(listItem.progress.stage, "calling");
    assert.equal(listItem.error.code, "input_unreadable");
    assert.equal(listItem.error.message, "Job details are only available on this computer.");
    assert.equal(listItem.error.repair, undefined);
    assert.deepEqual(listItem.failure.tools, ["samtools"]);
    assert.equal(listItem.origin.people, undefined);

    // 2. Remote GET /api/next/jobs/:id (detail): zero host path strings anywhere, including detail keys.
    const remoteDetail = await rawRequest(baseURL, "/api/next/jobs/leak1", {
        headers: { host: remoteHost, cookie },
    });
    assert.equal(remoteDetail.status, 200);
    for (const secret of forbiddenSubstrings) {
        assert.ok(!remoteDetail.text.includes(secret), `Remote /api/next/jobs/:id leaked ${secret}: ${remoteDetail.text}`);
    }
    const detail = remoteDetail.json();
    assert.equal(detail.id, "leak1");
    assert.equal(detail.params, undefined);
    assert.equal(detail.inputs, undefined);
    assert.equal(detail.invocation, undefined);
    assert.equal(detail.progress.message, undefined);
    assert.equal(detail.error.message, "Job details are only available on this computer.");
    assert.equal(detail.result.inputs, undefined);
    assert.equal(detail.result.resources, undefined);
    assert.equal(detail.result.manifest, undefined);
    assert.equal(detail.result.provenance, undefined);
    assert.equal(detail.result.outputs.length, 1);
    assert.equal(detail.result.outputs[0].path, "sample.vcf.gz");
    assert.equal(detail.result.outputs[0].label, undefined);
    assert.equal(detail.result.outputs[0].canonical_path, undefined);
    assert.equal(detail.result.outputs[0].index, undefined);
    assert.equal(detail.result.outputs[0].artifact, undefined);
    assert.equal(detail.result.outputs[0].metrics.format, "vcf.gz");
    assert.equal(detail.result.outputs[0].metrics.source_path, undefined);
    assert.equal(detail.result.metrics.haplogroup, "R-M269");
    assert.equal(detail.result.metrics.autosomal_called, 650000);
    assert.equal(detail.result.metrics.reference_path, undefined);
    assert.equal(detail.result.metrics.note, undefined);
    assert.deepEqual(detail.result.details.tree, { name: "YFull", version: "12.01" });
    assert.deepEqual(detail.result.details.predictions, [{ Hg: "R-M269", Valid_markers: 42 }]);
    assert.equal(detail.result.details[spacedPath], undefined);
    assert.equal(detail.result.details[singleSlashPath], undefined);
    assert.equal(detail.result.details.output_dir, undefined);
    assert.equal(detail.result.details.verification, undefined);
    assert.equal(detail.result.warnings[0].code, "missing_index");
    assert.equal(detail.result.warnings[0].message, "Warning details are only available on this computer.");
    assert.equal(detail.result.warnings[0].path, undefined);

    // 3. Remote GET /api/next/jobs/:id/events (SSE): omits freeform message and SSE comments.
    const remoteEvents = await rawRequest(baseURL, "/api/next/jobs/leak1/events", {
        headers: { host: remoteHost, cookie },
    });
    assert.equal(remoteEvents.status, 200);
    for (const secret of forbiddenSubstrings) {
        assert.ok(!remoteEvents.text.includes(secret), `Remote /events leaked ${secret}: ${remoteEvents.text}`);
    }
    assert.match(remoteEvents.text, /"stage":"calling"/);
    assert.ok(!remoteEvents.text.includes('"message"'), `Remote /events must omit freeform progress.message: ${remoteEvents.text}`);

    // 4. Remote non-2xx JSON error response uses generic message and discloses zero paths.
    const remoteMissing = await rawRequest(baseURL, "/api/next/jobs/missing1", {
        headers: { host: remoteHost, cookie },
    });
    assert.equal(remoteMissing.status, 404);
    for (const secret of forbiddenSubstrings) {
        assert.ok(!remoteMissing.text.includes(secret), `Remote 404 leaked ${secret}: ${remoteMissing.text}`);
    }
    assert.deepEqual(remoteMissing.json(), {
        error: { code: "unknown_job", message: "Request failed." },
    });

    // 5. Remote unexpected upstream content type (text/plain) is rejected with 502 JSON error.
    const unexpectedCt = await rawRequest(baseURL, "/api/next/jobs/unexpected-ct", {
        headers: { host: remoteHost, cookie },
    });
    assert.equal(unexpectedCt.status, 502);
    for (const secret of forbiddenSubstrings) {
        assert.ok(!unexpectedCt.text.includes(secret), `Remote unexpected content-type leaked ${secret}: ${unexpectedCt.text}`);
    }
    assert.equal(unexpectedCt.json().error.code, "unexpected_upstream_content_type");

    // 6. Local desktop request still receives the unmodified local job payload.
    const desktopDetail = await rawRequest(baseURL, "/api/next/jobs/leak1", {
        headers: { "x-gfc-token": apiToken },
    });
    assert.equal(desktopDetail.status, 200);
    assert.equal(desktopDetail.json().result.outputs[0].canonical_path, posixPath);
});

test("#2646: remote SSE forwarding applies backpressure via pipeline Transform on slow readers", async (t) => {
    const env = await setupServer(t);
    await env.desktop("/api/remote-access/config", { body: { action: "enable", password: "sse-backpressure-pw" } });
    const login = await env.remote("/api/remote-access/login", {
        method: "POST",
        body: { password: "sse-backpressure-pw" },
    });
    assert.equal(login.status, 200);
    const cookie = cookiePair(login.headers["set-cookie"]);

    const response = await new Promise((resolve, reject) => {
        const req = httpRequest(env.baseURL, {
            path: "/api/next/jobs/qc1/events",
            method: "GET",
            headers: { host: env.remoteHost, cookie },
        }, resolve);
        req.on("error", reject);
        req.end();
    });
    assert.equal(response.statusCode, 200);
    // Pause client consumption to exercise real backpressure across pipeline(source, sanitize, response).
    response.pause();
    assert.equal(env.sseClients.size, 1);
    const [upstreamClient] = [...env.sseClients];
    let backpressureObserved = false;
    let sent = 1;
    const filler = "x".repeat(4096);
    const producer = (async () => {
        for (let i = 2; i <= 500; i++) {
            sent = i;
            const ok = upstreamClient.write(
                `event: progress\nid: ${i}\ndata: ${JSON.stringify({
                    seq: i,
                    stage: `step-${i}`,
                    message: `Cannot open /sample.bam at /Genome Data/cohort/${i}.bam ${filler}`,
                })}\n\n`,
            );
            if (!ok) {
                backpressureObserved = true;
                break;
            }
        }
        upstreamClient.end();
    })();
    await producer;
    const received = [];
    response.on("data", (chunk) => received.push(chunk.toString("utf8")));
    response.resume();
    await once(response, "end");
    const combined = received.join("");
    assert.equal(backpressureObserved, true, "expected paused remote reader to propagate backpressure upstream");
    assert.ok(combined.includes(`"stage":"step-${sent}"`));
    assert.ok(!combined.includes("/sample.bam"));
    assert.ok(!combined.includes("/Genome Data"));
});

test("#2663: remote listener skips ports already bound on 127.0.0.1 even when wildcard :: bind succeeds", async (t) => {
    let imposterHits = 0;
    const imposter = createServer((_req, res) => {
        imposterHits += 1;
        res.writeHead(400, { "content-type": "application/json" }).end("{}");
    }).listen(0, "127.0.0.1");
    await once(imposter, "listening");
    t.after(() => {
        imposter.closeAllConnections();
        return new Promise((resolve) => imposter.close(resolve));
    });
    const occupiedPort = imposter.address().port;

    let env;
    // Simulate Windows/BSD wildcard shadowing: binding "::" on occupiedPort succeeds alongside 127.0.0.1:occupiedPort
    // (using ipv6Only: true on Linux reproduces the same kernel routing where 127.0.0.1 traffic hits the imposter).
    const remoteListener = createRemoteListener({
        getDesktopPort: () => occupiedPort - 1,
        handleRequest: (req, res) => env.handler(req, res),
        discoverAddresses: async () => ({
            hostnames: ["remote-host.example", "192.168.1.42"],
            targets: [{ host: "remote-host.example", kind: "tailscale" }],
        }),
        createHttpServer(requestListener) {
            const server = createServer(requestListener);
            const origListen = server.listen.bind(server);
            server.listen = (opts, ...rest) => {
                if (opts && typeof opts === "object" && opts.host === "::" && opts.port === occupiedPort) {
                    return origListen({ ...opts, ipv6Only: true }, ...rest);
                }
                return origListen(opts, ...rest);
            };
            return server;
        },
    });
    t.after(() => remoteListener.stop());
    env = await setupServer(t, { remoteListener });

    // Auto-selected port must skip occupiedPort rather than binding a shadowed wildcard listener.
    const enableRes = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "shadow-port-password" },
    });
    assert.equal(enableRes.status, 200);
    const remotePort = enableRes.json().remotePort;
    assert.ok(Number.isInteger(remotePort) && remotePort > 0);
    assert.notEqual(remotePort, occupiedPort, "Remote listener must skip a port already occupied on 127.0.0.1");

    const nextRes = await rawRequest(`http://127.0.0.1:${remotePort}`, "/next/", {
        headers: { host: `remote-host.example:${remotePort}` },
    });
    assert.equal(nextRes.status, 200, `Remote listener must accept Host: remote-host.example:${remotePort}`);
    assert.equal(imposterHits, 0, "Imposter on 127.0.0.1:occupiedPort must never receive remote-listener traffic");

    // Explicit server.remote_port pointing at a port occupied on 127.0.0.1 must fail cleanly instead of binding shadowed.
    const disableRes = await env.desktop("/api/remote-access/config", { body: { action: "disable" } });
    assert.equal(disableRes.status, 200);
    await writeFile(env.configFile, `[server]\nremote_port = ${occupiedPort}\n`);
    const explicitRes = await env.desktop("/api/remote-access/config", {
        body: { action: "enable", password: "shadow-port-password" },
    });
    assert.equal(explicitRes.status, 409);
    assert.equal(explicitRes.json().code, "remote_listener_failed");
    assert.equal(imposterHits, 0);
});

test("#2663: remote listener verifies loopback ownership after wildcard bind to catch TOCTOU shadowing and IPv6-only fallback", async (t) => {
    // Part 1: TOCTOU race — another listener binds 127.0.0.1:racedPort after any pre-bind probe,
    // while wildcard "::" bind still succeeds (Windows/BSD behavior). Post-bind verification must reject it.
    const probe = createServer().listen(0, "127.0.0.1");
    await once(probe, "listening");
    const racedPort = probe.address().port;
    await new Promise((resolve) => probe.close(resolve));

    let imposterHits = 0;
    const imposter = createServer((_req, res) => {
        imposterHits += 1;
        res.writeHead(400, { "content-type": "application/json" }).end("{}");
    });
    t.after(() => {
        imposter.closeAllConnections();
        return new Promise((resolve) => (imposter.listening ? imposter.close(resolve) : resolve()));
    });

    let racedOnce = false;
    const remoteListener = createRemoteListener({
        getDesktopPort: () => racedPort - 1,
        handleRequest: (_req, res) => {
            res.writeHead(200, { "content-type": "text/plain" }).end("toctou-ok");
        },
        discoverAddresses: async () => ({
            hostnames: ["remote-host.example"],
            targets: [{ host: "remote-host.example", kind: "tailscale" }],
        }),
        createHttpServer(requestListener) {
            const server = createServer(requestListener);
            const origListen = server.listen.bind(server);
            server.listen = (opts, ...rest) => {
                if (opts && typeof opts === "object" && opts.host === "::" && opts.port === racedPort && !racedOnce) {
                    racedOnce = true;
                    imposter.listen(racedPort, "127.0.0.1", () => {
                        origListen({ ...opts, ipv6Only: true }, ...rest);
                    });
                    return server;
                }
                return origListen(opts, ...rest);
            };
            return server;
        },
    });
    t.after(() => remoteListener.stop());

    const toctouStatus = await remoteListener.sync({ enabled: true });
    assert.equal(toctouStatus.listening, true);
    const remotePort = toctouStatus.port;
    assert.ok(Number.isInteger(remotePort) && remotePort > 0);
    assert.notEqual(remotePort, racedPort, "Post-bind verification must reject a TOCTOU-shadowed wildcard port");

    const nextRes = await rawRequest(`http://127.0.0.1:${remotePort}`, "/next/", {
        headers: { host: `remote-host.example:${remotePort}` },
    });
    assert.equal(nextRes.status, 200);
    assert.equal(nextRes.text, "toctou-ok");
    assert.equal(imposterHits, 0);

    // Part 2: When "::" silently binds IPv6-only (e.g. OS-enforced IPV6_V6ONLY=1), fallback to 0.0.0.0 serves IPv4.
    const attemptedHosts = [];
    const ipv6OnlyListener = createRemoteListener({
        getDesktopPort: () => remotePort,
        handleRequest: (_req, res) => {
            res.writeHead(200, { "content-type": "text/plain" }).end("ipv4-fallback-ok");
        },
        discoverAddresses: async () => ({
            hostnames: ["remote-host.example"],
            targets: [{ host: "remote-host.example", kind: "tailscale" }],
        }),
        createHttpServer(requestListener) {
            const server = createServer(requestListener);
            const origListen = server.listen.bind(server);
            server.listen = (opts, ...rest) => {
                if (opts && typeof opts === "object") {
                    attemptedHosts.push(opts.host);
                    if (opts.host === "::") {
                        return origListen({ ...opts, ipv6Only: true }, ...rest);
                    }
                }
                return origListen(opts, ...rest);
            };
            return server;
        },
    });
    t.after(() => ipv6OnlyListener.stop());
    const status = await ipv6OnlyListener.sync({ enabled: true });
    assert.equal(status.listening, true);
    assert.ok(Number.isInteger(status.port) && status.port > 0);
    assert.ok(attemptedHosts.includes("0.0.0.0"), "Listener must fall back to 0.0.0.0 when :: refuses IPv4 loopback");
    const v4Res = await rawRequest(`http://127.0.0.1:${status.port}`, "/next/", {
        headers: { host: `remote-host.example:${status.port}` },
    });
    assert.equal(v4Res.status, 200);
    assert.equal(v4Res.text, "ipv4-fallback-ok");
});
