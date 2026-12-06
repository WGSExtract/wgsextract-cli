import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { cp, mkdir, mkdtemp, readFile, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { parse as parseToml } from "smol-toml";
import { dataEnvironment } from "./workspace-fixture.mjs";

const { createRequestHandler } = await import("../dist/web/src/server/routes.js");
const { RemoteAccessStore } = await import("../dist/web/src/server/remote-access.js");
const { buildRemoteAddresses } = await import("../dist/web/src/server/remote-addresses.js");
const { createRemoteListener } = await import("../dist/web/src/server/remote-listener.js");
const { passwordFingerprint } = await import("../dist/web/src/server/remote-access-config.js");
const { appSettingsPath } = await import("../dist/web/src/server/workspace-location.js");
const { usersWorkspaceFor } = await import("../dist/web/src/server/users-workspace.js");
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
    const payload = body === undefined ? undefined : (typeof body === "string" ? body : JSON.stringify(body));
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
                const text = Buffer.concat(chunks).toString("utf8");
                resolve({
                    status: response.statusCode,
                    headers: response.headers,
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

async function setupServer(t, { allowedFiles = true } = {}) {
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
    const outsidePath = path.join(await realpath(tempRoot), "secret.txt");
    const linkPath = path.join(allowedRoot, "escape.txt");
    await writeFile(reportPath, "<!doctype html><h1>QC Report</h1><script>alert(1)</script>");
    await writeFile(vcfPath, "vcf-binary-payload-bytes");
    await writeFile(outsidePath, "top-secret-outside-root");
    if (process.platform !== "win32") await symlink(outsidePath, linkPath);

    const libraryId = createHash("sha256").update(vcfPath).digest("hex");
    const outputs = [
        { path: reportPath },
        { path: vcfPath },
        { path: outsidePath },
        ...(process.platform !== "win32" ? [{ path: linkPath }] : []),
    ];
    let allowedPaths = allowedFiles ? [allowedRoot] : [];
    const cliToken = "fake-cli-bearer-token-never-exposed";
    const upstream = createServer((req, res) => {
        if (req.headers.authorization !== `Bearer ${cliToken}`) {
            res.writeHead(401).end();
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
                people: [{ id: "p1", name: "Alice", files: [{ id: libraryId, name: "variants.vcf.gz", location: vcfPath, size_bytes: 24, status: "ready" }] }],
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
        upstream.closeAllConnections();
        return new Promise((resolve) => upstream.close(resolve));
    });
    const upstreamAddress = { url: `http://127.0.0.1:${upstream.address().port}/v1`, token: cliToken };

    let nowMs = Date.parse("2026-12-06T12:00:00.000Z");
    const remoteAccessStore = new RemoteAccessStore({
        storePath: () => path.join(tempRoot, "remote-sessions.json"),
        now: () => nowMs,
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
        manifest,
        maxBodyBytes: 1_048_576,
        remoteAccessStore,
        repoRoot: path.resolve(".."),
        async runProcess() { return { exitCode: 0, stdout: "", stderr: "" }; },
        shutdown() {},
        sourceBundleRoot: tempRoot,
        webRoot: tempRoot,
    };

    const server = createServer(createRequestHandler(context)).listen(0, "127.0.0.1");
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
        sessions: [],
        remoteListening: false,
        remoteUrls: [],
    });
    const desktopNext = await rawRequest(env.baseURL, "/next/");
    assert.equal(desktopNext.status, 200);
    assert.ok(desktopNext.text.includes(`<meta name="gfc-api-token" content="${apiToken}">`));

    // Every non-desktop page & auth route is refused when off, and never leaks apiToken.
    for (const target of ["/", "/next/", "/sign-in", "/classic/", "/index.html", "/viewer", "/viewer/context", "/next/assets/app.js", "/api/remote-access/status"]) {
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

    // Non-desktop / redirects to /next/, and /next/ + /sign-in serve page WITHOUT desktop token.
    const rootRedirect = await env.remote("/");
    assert.equal(rootRedirect.status, 302);
    assert.equal(rootRedirect.headers.location, "/next/");
    for (const pagePath of ["/next/", "/sign-in"]) {
        const page = await env.remote(pagePath);
        assert.equal(page.status, 200);
        assert.ok(!page.text.includes(apiToken), `${pagePath} must never contain desktop apiToken`);
        assert.ok(page.text.includes('<meta name="gfc-api-token" content="">'));
        assert.ok(page.text.includes('<meta name="wgse-remote-access" content="1">'));
    }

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
    // Even over loopback, a request carrying a remote session cookie is refused token pages!
    for (const tokenPage of ["/classic/", "/viewer"]) {
        const loopbackWithSession = await rawRequest(env.baseURL, tokenPage, { headers: { cookie } });
        assert.equal(loopbackWithSession.status, 403, `Loopback remote session must be refused ${tokenPage}`);
        assert.ok(!loopbackWithSession.text.includes(apiToken));
    }
    const loopbackNextWithSession = await rawRequest(env.baseURL, "/next/", { headers: { cookie } });
    assert.equal(loopbackNextWithSession.status, 200);
    assert.ok(!loopbackNextWithSession.text.includes(apiToken));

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
