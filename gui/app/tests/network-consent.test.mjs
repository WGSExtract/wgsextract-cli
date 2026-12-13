import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { chromium } from "playwright";
import { completeLifecycleSetup } from "../../scripts/ui-driver-setup.mjs";
import { effectiveNetworkMode, networkAllowed } from "../dist/shared/network-settings.js";
import { loadLocalizedBundle } from "../dist/web/src/server/bundle-loader.js";
import { createProcessManager } from "../dist/web/src/server/process-runner.js";
import { createRequestHandler } from "../dist/web/src/server/routes.js";
import { migrateNetworkSettingsAfterCompletedSetup, readNetworkSettings, saveNetworkSettings } from "../dist/web/src/server/network-settings.js";
import { createNetworkCostDetector, systemNetworkCost } from "../dist/web/src/server/network-cost/detector.js";
import { withCliNetworkPolicy } from "../dist/web/src/server/cli-network-policy.js";
import { appSettingsPath } from "../dist/web/src/server/workspace-location.js";
import { isolateWorkspaceEnvironment } from "./workspace-fixture.mjs";

const app = path.resolve(import.meta.dirname, "..");
const bundledChromium = chromium.executablePath();
const fallbackChromium = existsSync(bundledChromium) ? bundledChromium
    : process.platform === "linux" && existsSync("/usr/bin/chromium") ? "/usr/bin/chromium" : undefined;
const browserStartupTimeout = 30_000;
const fixtureTimeout = 6_000;

async function launchConsentBrowser() {
    const options = { timeout: browserStartupTimeout, viewport: { width: 1060, height: 780 } };
    try {
        // #1775: Playwright's headless shell starts faster than full Chromium under contention.
        return await chromium.launchPersistentContext("", options);
    } catch (error) {
        // Local installs may have only a full browser. Do not retry launch timeouts.
        if (!(error instanceof Error) || !error.message.includes("Executable doesn't exist at ")) throw error;
        if (fallbackChromium) return chromium.launchPersistentContext("", { ...options, executablePath: fallbackChromium });
        return undefined;
    }
}

async function within(promise, description) {
    let timer;
    try {
        return await Promise.race([promise, new Promise((_, reject) => {
            timer = setTimeout(() => reject(new Error(`${description} timed out after ${fixtureTimeout} ms`)), fixtureTimeout);
        })]);
    } finally {
        clearTimeout(timer);
    }
}

async function isolatedRoot(t) {
    const root = await mkdtemp(path.join(tmpdir(), "net-consent-"));
    isolateWorkspaceEnvironment(t, root);
    t.after(() => rm(root, { recursive: true, force: true }));
    return root;
}

async function browserFixture(t, { cost = "unconstrained", cli = false, deferRenderedBindings = false, openBrowser, settingsActions = [], homeSections, extraPages = [], withNext = false } = {}) {
    t.mock.method(systemNetworkCost, "detect", async () => cost);
    const bundleRoot = await mkdtemp(path.join(tmpdir(), "net-consent-"));
    const renderedBindings = deferRenderedBindings ? Promise.withResolvers() : undefined;
    const pendingRequests = new Set();
    const manager = createProcessManager({ maxOutputBytes: 1048576, maxErrorBytes: 65536 });
    const server = createServer();
    let browserContext;
    t.after(async () => {
        renderedBindings?.resolve();
        try {
            if (browserContext) await within(browserContext.close(), "Closing Chromium");
        } finally {
            if (server.listening) {
                const closed = new Promise((resolve) => server.close(resolve));
                server.closeAllConnections();
                await within(closed, "Closing the fixture HTTP server");
            }
            await within(manager.terminateAllProcesses(), "Stopping setup processes");
            await within(Promise.allSettled(pendingRequests), "Draining fixture requests");
            await rm(bundleRoot, { recursive: true, force: true });
        }
    });
    isolateWorkspaceEnvironment(t, bundleRoot);
    if (cli) {
        const posix = path.join(bundleRoot, "scripts", "posix");
        const windows = path.join(bundleRoot, "scripts", "windows");
        await mkdir(posix, { recursive: true });
        await mkdir(windows, { recursive: true });
        await writeFile(path.join(posix, "run-wgsextract.sh"), 'case " $* " in *" --network low "*) echo CLI_NETWORK_LOW;; *) exit 2;; esac\n');
        await writeFile(path.join(windows, "run-wgsextract.ps1"), 'if (($args -join " ") -match "(^| )--network low( |$)") { Write-Output CLI_NETWORK_LOW } else { exit 2 }\n');
    }
    await writeFile(path.join(bundleRoot, "manifest.json"), JSON.stringify({
        id: "wgs-extract", displayName: "WGS Extract", summary: "Desktop consent fixture.",
        setup: { steps: [{ id: "bootstrap", kind: "pathTool", label: "Bootstrap fixture", value: process.execPath }] },
        pages: [
            { id: "home", title: "Home", summary: "Available offline.", sections: homeSections ?? [{ id: "main", actions: cli ? [{
                id: "inspect", title: "Inspect fixture", command: { executable: "{{bundleRoot}}/scripts/run-wgsextract.sh", arguments: ["inspect"] },
            }] : [] }] },
            { id: "settings", title: "Settings", summary: "App preferences.", sections: [{ id: "settings", actions: settingsActions }] },
            ...extraPages,
        ],
    }));
    const repoRoot = path.dirname(app);
    const load = (locale) => loadLocalizedBundle(locale, repoRoot, bundleRoot, bundleRoot);
    const loaded = await load();
    let distRoot = path.join(app, "dist");
    if (withNext) {
        const compiled = distRoot;
        distRoot = path.join(bundleRoot, "dist");
        for (const dir of ["shared", "web/src/client"]) {
            await cp(path.join(compiled, dir), path.join(distRoot, dir), { recursive: true });
        }
        await mkdir(path.join(distRoot, "next"));
        await writeFile(path.join(distRoot, "next", "index.html"), '<meta name="gfc-api-token" content=""><h1>Next fixture</h1>');
    }
    const handle = createRequestHandler({
        ...loaded, apiToken: "browser-consent-test", repoRoot, maxBodyBytes: 1048576,
        distRoot, webRoot: path.join(app, "web"), bundleRoot,
        ...(withNext ? { uiOverride: "classic" } : {}),
        dynamicActions: new Map(), localizedBundleLoader: { load }, runProcess: withCliNetworkPolicy(manager.runProcess), openBrowser,
    });
    server.on("request", (request, response) => {
        const pending = handle(request, response);
        pendingRequests.add(pending);
        void pending.finally(() => pendingRequests.delete(pending));
    });
    await within(new Promise((resolve, reject) => {
        server.once("error", reject);
        server.listen(0, "127.0.0.1", resolve);
    }), "Starting the fixture HTTP server");
    // Use Chromium's first tab; don't create another renderer through a remote connection during startup.
    browserContext = await launchConsentBrowser();
    if (!browserContext) {
        t.skip("Requires installed Chromium.");
        return;
    }
    const [page] = browserContext.pages();
    assert.ok(page, "Chromium started without an initial page");
    const origin = `http://127.0.0.1:${server.address().port}`;
    const setupCalls = [], external = [];
    await page.route((url) => url.origin !== origin, (route) => {
        external.push(route.request().url());
        return route.abort();
    });
    page.on("request", (request) => {
        const url = new URL(request.url());
        if (url.origin === origin && url.pathname === "/api/setup/stream") setupCalls.push(url.pathname);
    });
    await page.addInitScript(() => {
        window.WGSEXTRACT_GUI_AUTO_UPDATE = true;
        window.updateRequests = [];
        window.__TAURI__ = {
            event: { listen: async () => {
                document.documentElement.dataset.testUpdaterReady = "true";
            } },
            core: { invoke: async (command) => {
                if (command.startsWith("gfc_update_")) window.updateRequests.push(command);
                if (command === "gfc_update_check") document.documentElement.dataset.testStartupUpdate = "true";
                return { currentVersion: "0.8.10" };
            } },
        };
    });
    if (renderedBindings) {
        await page.route("**/client/events.js", async (route) => {
            await renderedBindings.promise;
            await route.continue();
        }, { times: 1 });
    }
    // Keep Playwright's page timeout: loading local modules can take longer than fixture cleanup under CPU contention.
    await page.goto(origin, { waitUntil: "domcontentloaded" });
    await page.locator("html[data-test-updater-ready]").waitFor({ state: "attached" });
    return {
        page, external, setupCalls,
        updates: () => page.evaluate(() => window.updateRequests),
        startupUpdate: () => page.locator("html[data-test-startup-update]").waitFor({ state: "attached" }),
        resumeRenderedBindings: () => renderedBindings?.resolve(),
    };
}

const browserTestOptions = { timeout: 120_000 };

test("#2009: Classic switches to Next even with the Classic launch override", browserTestOptions, async (t) => {
    const fixture = await browserFixture(t, { withNext: true });
    if (!fixture) return;
    const { page } = fixture;
    await page.getByRole("button", { name: "Not now" }).click();
    const origin = new URL(page.url()).origin;
    const switchUI = page.getByRole("button", { name: "Switch to new", exact: true });
    await page.route("**/api/ui-preference", (route) => route.fulfill({ status: 500, json: {} }), { times: 1 });
    await switchUI.click();
    await page.getByText("The interface preference wasn’t saved.").waitFor();
    assert.equal(page.url(), `${origin}/`);
    await page.getByRole("button", { name: "Switch once", exact: true }).click();
    await page.waitForURL(`${origin}/next/`);
    assert.equal(JSON.parse(await readFile(appSettingsPath(), "utf8")).ui, undefined);

    await page.goto(`${origin}/`);
    const saved = page.waitForResponse((response) => response.url() === `${origin}/api/ui-preference` && response.ok());
    await switchUI.click();
    assert.deepEqual((await saved).request().postDataJSON(), { ui: "next" });
    await page.waitForURL(`${origin}/next/`);
    await page.getByRole("heading", { name: "Next fixture" }).waitFor(); // locator-guard: dynamic — fixture page or action label
    assert.equal(JSON.parse(await readFile(appSettingsPath(), "utf8")).ui, "next");
});

async function holdFileStateResponse(page, exercise) {
    const release = Promise.withResolvers();
    await page.route("**/api/file-state", async (route) => {
        const response = await route.fetch();
        await release.promise;
        await route.fulfill({ response });
    }, { times: 1 });
    await page.evaluate(() => {
        const { promise, resolve } = Promise.withResolvers();
        window.fileStateFrame = promise;
        const read = Response.prototype.text;
        Response.prototype.text = async function () {
            const text = await read.call(this);
            if (this.url.endsWith("/api/file-state")) {
                Response.prototype.text = read;
                // Give the app a frame after consuming the response while the input is still down.
                requestAnimationFrame(() => requestAnimationFrame(resolve));
            }
            return text;
        };
    });
    try {
        await exercise(async () => {
            release.resolve();
            await page.evaluate(() => window.fileStateFrame);
        });
    } finally {
        release.resolve();
    }
}

test("#2112 scheduled redraws preserve pointer and keyboard activation", browserTestOptions, async (t) => {
    const fixture = await browserFixture(t, { extraPages: [{
        id: "bam", title: "BAM tools", summary: "BAM formats.", sections: [{
            id: "formats", title: "Microarray formats",
            actions: [{ id: "check", title: "Check formats", command: { executable: "run-wgsextract.sh", arguments: ["microarray", "compare"] } }],
        }],
    }] });
    if (!fixture) return;
    const { page } = fixture;
    await page.getByRole("button", { name: "Not now" }).click();
    const advanced = page.getByRole("radio", { name: "Advanced" });
    const check = page.getByRole("button", { name: "Check formats", exact: true }); // locator-guard: dynamic — fixture page or action label
    await holdFileStateResponse(page, async (finishResponse) => {
        await page.getByRole("button", { name: "BAM tools", exact: true }).click(); // locator-guard: dynamic — fixture page or action label
        await check.waitFor();
        await advanced.hover();
        await page.mouse.down();
        await finishResponse();
        await page.mouse.up();
    });
    await page.getByRole("radio", { name: "Advanced", checked: true }).waitFor();

    const header = page.getByRole("button", { name: "Microarray formats", exact: true }); // locator-guard: dynamic — fixture page or action label
    await holdFileStateResponse(page, async (finishResponse) => {
        await header.click();
        await check.waitFor();
        await page.keyboard.down("Space");
        await finishResponse();
        await page.keyboard.up("Space");
    });
    await page.getByRole("button", { name: "Microarray formats", exact: true, expanded: false }).waitFor(); // locator-guard: dynamic — fixture page or action label

    await advanced.focus();
    await page.keyboard.down("Enter");
    await page.evaluate(() => {
        window.dispatchEvent(new Event("wgsextract-gui-show-about"));
        return new Promise(resolve => requestAnimationFrame(resolve));
    });
    const about = page.getByRole("dialog", { name: /About/ });
    assert.equal(await about.isVisible(), false);
    await page.keyboard.up("Enter");
    await about.and(page.locator(":focus")).waitFor();
});

test("#1972 screen-reader names, disclosure keys, sidebar contrast and action tab order", browserTestOptions, async (t) => {
    const title = "Extract & Transform";
    const opened = [];
    const fixture = await browserFixture(t, { openBrowser: async (url) => { opened.push(url.hash); }, extraPages: [
        { id: "fastq", title, sidebarGroup: "FASTQ", summary: "FASTQ tools.", sections: [{ id: "summary" }] },
        { id: "bam", title, sidebarGroup: "BAM / CRAM", summary: "BAM tools.", sections: [{
            id: "formats", title: "Microarray formats", controls: [{ id: "fixture_input", label: "Input file", kind: "text" }, {
                id: "formats", kind: "checkboxGroup", label: "Formats", layout: "rows",
                options: [{ id: "ancestry", group: "AncestryDNA", title: "v1" }, { id: "myheritage", group: "MyHeritage", title: "v1" }],
            }], actions: [
                { id: "generate", title: "Generate", command: { executable: "run-wgsextract.sh", arguments: ["reads", "align"] } },
                { id: "missing", title: "Missing input", command: { executable: "run-wgsextract.sh", arguments: ["reads", "sort", "{{fixture_input}}"] } },
                { id: "check", title: "Check formats", command: { executable: "run-wgsextract.sh", arguments: ["microarray", "compare"] } },
            ],
        }, { id: "refinements", title: "Refinements", subsection: true }] },
    ] });
    if (!fixture) return;
    const { page } = fixture;
    await page.getByRole("button", { name: "Not now" }).click();
    const bam = page.getByRole("button", { name: `BAM / CRAM: ${title}`, exact: true });
    const fastq = page.getByRole("button", { name: `FASTQ: ${title}`, exact: true });
    await bam.click();
    await bam.and(page.locator('[aria-current="page"]')).waitFor();
    assert.equal(await fastq.getAttribute("aria-current"), null);
    await page.getByRole("checkbox", { name: "MyHeritage v1", exact: true }).waitFor(); // locator-guard: dynamic — fixture page or action label

    await page.getByRole("radio", { name: "Advanced" }).click();
    const header = page.getByRole("button", { name: "Microarray formats", exact: true }); // locator-guard: dynamic — fixture page or action label
    await header.and(page.locator('[aria-expanded="false"]')).waitFor();
    const controlled = (await header.getAttribute("aria-controls")).split(" ");
    const refinements = page.locator(`#${controlled[1]}`);
    await refinements.waitFor({ state: "attached" });
    assert.equal(await refinements.isVisible(), false);
    await header.getByText("Microarray formats", { exact: true }).click(); // locator-guard: dynamic — fixture page or action label
    await header.and(page.locator('[aria-expanded="true"]')).waitFor();
    await refinements.getByRole("heading", { name: "Refinements" }).waitFor();
    await page.keyboard.press("Space");
    await header.and(page.locator('[aria-expanded="false"]')).waitFor();
    await page.keyboard.press("Enter");
    await header.and(page.locator('[aria-expanded="true"]')).waitFor();

    const generate = page.getByRole("button", { name: "Generate", exact: true });
    const check = page.getByRole("button", { name: "Check formats", exact: true }); // locator-guard: dynamic — fixture page or action label
    const missing = page.getByRole("button", { name: "Missing input", exact: true }); // locator-guard: dynamic — fixture page or action label
    const description = (button) => button.evaluate(element =>
        element.getAttribute("aria-describedby")?.split(" ").map(id => document.getElementById(id)?.textContent).join(" "));
    assert.match(await description(generate), /Validated.*real data/i);
    assert.equal(await missing.isDisabled(), true);
    assert.match(await description(missing), /Input file/);
    await page.getByText(/Missing: Input file/).waitFor();
    await generate.focus();
    await page.keyboard.press("Tab");
    await check.and(page.locator(":focus")).waitFor();
    await page.keyboard.press("Tab");
    const evidence = page.getByRole("button", { name: "Command certification evidence", exact: true });
    await evidence.and(page.locator(":focus")).waitFor();
    await page.keyboard.press("Enter");
    const directory = page.getByRole("region", { name: "Command certification evidence", exact: true });
    const firstEvidence = directory.getByRole("button", { name: "Generate: Validated" }); // locator-guard: dynamic — fixture page or action label
    await firstEvidence.waitFor();
    await page.keyboard.press("Tab");
    await firstEvidence.and(page.locator(":focus")).waitFor();
    await page.keyboard.press("Tab");
    const disabledActionEvidence = directory.getByRole("button", { name: "Missing input: Tested" }); // locator-guard: dynamic — fixture page or action label
    await disabledActionEvidence.and(page.locator(":focus")).waitFor();
    await page.evaluate(() => { delete window.__TAURI__; });
    const openEvidence = page.waitForResponse(response => response.url().endsWith("/api/certification/open") && response.ok());
    await page.keyboard.press("Enter");
    await openEvidence;
    assert.deepEqual(opened, ["#command-reads-sort"]);
    await saveNetworkSettings({ mode: "off" });
    const blockedEvidence = page.waitForResponse(response => response.url().endsWith("/api/certification/open") && response.status() === 403);
    await page.keyboard.press("Enter");
    await blockedEvidence;
    assert.deepEqual(opened, ["#command-reads-sort"]);

    const ratios = await page.evaluate(() => {
        const context = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
        const luminance = ([r, g, b]) => [r, g, b].reduce((sum, value, i) => {
            const s = value / 255;
            const linear = s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
            return sum + linear * [0.2126, 0.7152, 0.0722][i];
        }, 0);
        const pixel = (...colors) => {
            context.clearRect(0, 0, 1, 1);
            for (const color of colors) {
                context.fillStyle = color;
                context.fillRect(0, 0, 1, 1);
            }
            return luminance(context.getImageData(0, 0, 1, 1).data);
        };
        return Object.fromEntries(["light", "dark"].map(theme => {
            document.documentElement.dataset.theme = theme;
            const sidebar = getComputedStyle(document.querySelector(".sidebar")).backgroundColor;
            const contrast = (selector) => {
                const { backgroundColor, color } = getComputedStyle(document.querySelector(selector));
                const values = [pixel(sidebar, backgroundColor), pixel(sidebar, backgroundColor, color)].sort((a, b) => b - a);
                return (values[0] + 0.05) / (values[1] + 0.05);
            };
            return [theme, { mode: contrast(".ui-mode-option.active"), nav: contrast(".nav-item.active") }];
        }));
    });
    for (const [theme, labels] of Object.entries(ratios)) {
        for (const [label, ratio] of Object.entries(labels)) {
            t.diagnostic(`${theme} ${label} contrast: ${ratio.toFixed(2)}:1`);
            assert.ok(ratio >= 4.5, `${theme} ${label} contrast is below WCAG AA`);
        }
    }
});

test("#1726 the app and sandboxed result card launch help only on a trusted click", browserTestOptions, async (t) => {
    const opened = [];
    const fixture = await browserFixture(t, {
        openBrowser: async (url) => { opened.push(url.href); },
        settingsActions: [{
            id: "diagnostics", title: "Run fixture", tooltip: "Run diagnostics fixture",
            command: { executable: process.execPath, arguments: ["--version"] },
        }],
    });
    if (!fixture) return;
    const { page, external } = fixture;
    await page.getByRole("button", { name: "Not now" }).click();
    await page.getByRole("combobox", { name: /^Network mode/ }).waitFor();
    const pageUrl = "https://wgse.bio/wgsextract-cli/docs/error-codes.html";
    const errorUrl = `${pageUrl}#fastq_input_missing`;
    const warningUrl = `${pageUrl}#low_coverage`;
    await page.evaluate(async (docUrl) => {
        const { actionNoticeKey } = await import("/client/result-view.js");
        const { state } = await import("/client/state.js");
        const { scheduleRender } = await import("/client/rerender.js");
        const reference = { pageID: "settings", sectionID: "settings", actionID: "diagnostics" };
        state.actionResultNotices.set(actionNoticeKey(reference, {}), {
            kind: "failure", message: "Input does not exist.", docUrl,
        });
        scheduleRender();
    }, errorUrl);
    const bannerLink = page.getByRole("button", { name: "Troubleshooting guide" });
    assert.equal(await bannerLink.getAttribute("href"), null);
    // A programmatic click on a rendered link is not a request from the user.
    await bannerLink.evaluate((link) => link.click());
    assert.deepEqual(opened, []);
    const bannerLaunch = page.waitForResponse((response) => response.url().endsWith("/api/docs/open"));
    await bannerLink.press("Enter");
    assert.equal((await bannerLaunch).status(), 200);

    await page.route("**/api/result/card", (route) => route.fulfill({ json: {
        name: "example.card.html", path: "example.card.html",
        html: `<p>Low coverage. <a data-diagnostic-doc href="${warningUrl}" target="_blank" rel="noopener noreferrer">Troubleshooting guide</a></p>`,
    } }));
    await page.evaluate(async () => {
        const { openResultCard } = await import("/client/result-card-dialog.js");
        await openResultCard("example.card.html", {});
    });
    const frame = page.frameLocator(".result-card-frame");
    const cardLink = frame.getByRole("button", { name: "Troubleshooting guide" });
    await cardLink.waitFor();
    assert.equal(await frame.locator("a[href]").count(), 0, "The browser's link menu must not bypass Network mode");
    assert.deepEqual(opened, [errorUrl]);
    const launched = page.waitForResponse((response) => response.url().endsWith("/api/docs/open"));
    await cardLink.click();
    assert.equal((await launched).status(), 200);
    assert.deepEqual(opened, [errorUrl, warningUrl]);
    assert.deepEqual(external, [], "Only the system browser launcher may see the external URL");
});

test("#1674 bootstrap accepts both the pinned CLI and the network-aware tree", async (t) => {
    const root = await isolatedRoot(t);
    const appData = path.join(root, "App Data");
    const appDir = path.relative(root, path.join(appData, "runtime", "wgsextract-cli", "app"));
    const source = path.join(root, appDir, "src", "wgsextract_cli");
    await mkdir(path.join(source, "core"), { recursive: true });
    await writeFile(path.join(source, "__init__.py"), '__version__ = "0.8.10"\n');
    await writeFile(path.join(source, "core", "network_policy.py"), "");
    const windows = process.platform === "win32";
    const extension = windows ? "ps1" : "sh";
    const script = path.join(root, `bootstrap-reference-library.${extension}`);
    const localScript = path.join(root, `run-wgsextract.${extension}`);
    const optionsModule = path.join(source, "core", "network_options.py");
    const invocation = windows
        ? ["powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]]
        : ["/bin/sh", []];
    const [executable, args] = invocation;
    await writeFile(script, windows
        ? 'if ($args.Count -ne 0) { exit 2 }; Write-Output "BOOTSTRAPPED"\n'
        : 'if [ "$#" -ne 0 ]; then exit 2; fi; echo BOOTSTRAPPED\n');
    await writeFile(localScript, windows
        ? 'if (($args -join " ") -ne "info") { exit 2 }; Write-Output "LOCAL_RESULT"\n'
        : 'if [ "$*" != info ]; then exit 2; fi; echo LOCAL_RESULT\n');
    const manager = createProcessManager({ maxOutputBytes: 1024, maxErrorBytes: 1024 });
    t.after(() => manager.terminateAllProcesses());
    const run = withCliNetworkPolicy(manager.runProcess);
    const warnings = [];
    const env = Object.fromEntries(Object.entries(process.env)
        .filter(([key]) => !["WGSEXTRACT_APP_DIR", "WGSEXTRACT_GUI_APP_DATA"].includes(key.toUpperCase())));
    const launch = (target, flags, variable, value) => run(executable, [...args, target, ...flags], {
        cwd: root, env: { ...env, [windows ? variable.toLowerCase() : variable]: value },
        onStderr: (text) => warnings.push(text),
    });
    const bootstrap = (...flags) => launch(script, flags, "WGSEXTRACT_APP_DIR", appDir);
    await saveNetworkSettings({ consent: "accepted" });
    await saveNetworkSettings({ mode: "full" });
    assert.match((await bootstrap()).stdout, /BOOTSTRAPPED/);

    await saveNetworkSettings({ mode: "low" });
    assert.match((await bootstrap("--allow-large-download")).stdout, /BOOTSTRAPPED/);
    for (const mode of ["low", "off"]) {
        await saveNetworkSettings({ mode });
        warnings.length = 0;
        const result = await launch(localScript, ["info"], "WGSEXTRACT_GUI_APP_DATA", appData);
        assert.match(result.stdout, /LOCAL_RESULT/);
        assert.match(warnings.join(""), /cannot enforce Low Data or Off.*downloads still require/);
    }

    await writeFile(optionsModule, "");
    await writeFile(script, windows
        ? 'if (($args -join " ") -eq "--allow-large-download --network low") { Write-Output "BOOTSTRAPPED" } else { exit 2 }\n'
        : 'case "$*" in "--allow-large-download --network low") echo BOOTSTRAPPED;; *) exit 2;; esac\n');
    await saveNetworkSettings({ mode: "low" });
    assert.match((await bootstrap("--allow-large-download")).stdout, /BOOTSTRAPPED/);
});

test("#1591 first launch makes no outbound requests until OK, then starts setup and checks for updates", browserTestOptions, async (t) => {
    const fixture = await browserFixture(t);
    if (!fixture) return;
    const { page, external, setupCalls, updates, startupUpdate } = fixture;
    const dialog = page.getByRole("dialog", { name: "Network & Privacy" });
    const ok = dialog.getByRole("button", { name: "OK", exact: true });
    await ok.waitFor();
    assert.equal(await ok.evaluate((button) => document.activeElement === button), true);
    assert.match(await page.locator("main h2").textContent(), /Home$/);
    await page.evaluate(() => window.dispatchEvent(new Event("wgsextract-gui-check-for-updates")));
    assert.deepEqual({ external, setupCalls, updates: await updates() }, { external: [], setupCalls: [], updates: [] });

    const [setup] = await Promise.all([
        page.waitForResponse((response) => response.url().endsWith("/api/setup/stream")),
        startupUpdate(),
        ok.press("Enter"),
    ]);
    assert.equal(setup.status(), 200);
    // This test checks that setup starts. Teardown aborts and drains the stream.
    assert.equal(await page.getByRole("combobox", { name: /^Network mode/ }).inputValue(), "automatic");
    assert.equal(await page.getByRole("checkbox", { name: "Allow check for updates" }).isChecked(), true);
    assert.deepEqual(external, []);
});

test("#1975 Advanced Expand all and explicit collapses survive a reload", browserTestOptions, async (t) => {
    const fixture = await browserFixture(t, { homeSections: [
        { id: "sample", title: "Sample details", controls: [{ kind: "text", id: "sample", label: "Sample name" }] },
        { id: "output", title: "Output details", controls: [{ kind: "text", id: "stem", label: "Output name" }] },
    ] });
    if (!fixture) return;
    const { page } = fixture;
    await page.getByRole("button", { name: "Not now" }).click();
    await page.getByRole("radio", { name: "Advanced" }).click();
    const options = page.locator('[data-section-toggle="settings/standard-ui-options"]');
    await options.click();
    await page.getByLabel("Theme", { exact: true }).waitFor();
    const isHomeSave = (request) => {
        const { state: saved } = request.postDataJSON();
        return saved.selectedPageID === "home" && !saved.fieldValues?.sample;
    };
    const releaseHomeSave = Promise.withResolvers();
    const holdHomeSave = async (route) => {
        if (isHomeSave(route.request())) await releaseHomeSave.promise;
        await route.continue();
    };
    await page.route("**/api/state/save", holdHomeSave);
    const home = page.locator('[data-page-panel-id="home"]');
    const sample = home.getByRole("textbox", { name: "Sample name" });
    const output = home.getByRole("textbox", { name: "Output name" });
    const expandAll = home.getByRole("button", { name: "Expand all" });
    try {
        await page.locator("[data-page-id=home]").click();
        await expandAll.waitFor();
        assert.equal(await sample.count(), 0);
        await expandAll.click();
        await output.waitFor();
    } finally {
        releaseHomeSave.resolve();
        await page.unroute("**/api/state/save", holdHomeSave);
    }
    const fieldSaveStarted = Promise.withResolvers();
    const releaseFieldSave = Promise.withResolvers();
    const isFieldSave = (request) => {
        const { state: saved } = request.postDataJSON();
        return saved.fieldValues?.sample === "My sample" && saved.sectionExpansion?.["home/sample"] !== false;
    };
    await page.route("**/api/state/save", async (route) => {
        if (isFieldSave(route.request())) {
            fieldSaveStarted.resolve();
            await releaseFieldSave.promise;
        }
        await route.continue();
    });
    const fieldSaved = page.waitForResponse((response) => response.url().endsWith("/api/state/save") && isFieldSave(response.request()));
    try {
        await sample.fill("My sample");
        await sample.press("Tab");
        await within(fieldSaveStarted.promise, "Waiting for the field save");
        const collapseSaved = page.waitForResponse((response) =>
            response.url().endsWith("/api/state/save") &&
            response.request().postDataJSON().state.sectionExpansion?.["home/sample"] === false);
        await page.locator('[data-section-toggle="home/sample"]').click();
        assert.equal((await collapseSaved).status(), 200);
    } finally {
        releaseFieldSave.resolve();
    }
    assert.equal((await fieldSaved).status(), 200);
    await page.reload();
    await output.waitFor();
    assert.equal(await sample.count(), 0);
});

test("#1591 Not now opens Settings offline, turns off update checks, and the checkbox turns them back on", browserTestOptions, async (t) => {
    // #1815: Home must work even when startup's deferred bindings have not loaded.
    const fixture = await browserFixture(t, { deferRenderedBindings: true });
    if (!fixture) return;
    const { page, external, setupCalls, updates, startupUpdate, resumeRenderedBindings } = fixture;
    await page.getByRole("button", { name: "Not now" }).click();
    const mode = page.getByRole("combobox", { name: /^Network mode/ });
    await mode.waitFor();
    assert.equal(await mode.evaluate((element) => document.activeElement === element), true);
    assert.equal(await mode.inputValue(), "automatic");
    const allow = page.getByRole("checkbox", { name: "Allow check for updates" });
    assert.equal(await allow.isChecked(), false);
    await page.getByRole("button", { name: "Home" }).click();
    await page.getByText("Available offline.").waitFor(); // locator-guard: dynamic — fixture page or action label
    resumeRenderedBindings();
    assert.deepEqual({ external, setupCalls, updates: await updates() }, { external: [], setupCalls: [], updates: [] });
    await page.evaluate(() => window.dispatchEvent(new Event("wgsextract-gui-check-for-updates")));
    await page.waitForFunction(() => window.updateRequests.includes("gfc_update_check_from_menu"));
    assert.deepEqual(await updates(), ["gfc_update_check_from_menu"]);

    // Running setup yourself leaves update checks off until you allow them.
    await page.reload();
    await page.waitForLoadState("networkidle");
    await page.getByRole("button", { name: "Settings" }).click();
    const [setup] = await Promise.all([
        page.waitForResponse((response) => response.url().endsWith("/api/setup/stream")),
        page.getByRole("button", { name: "Run Setup", exact: true }).click(),
    ]);
    assert.equal(setup.status(), 200);
    assert.deepEqual(await updates(), []);
    const save = page.waitForResponse((response) => response.url().endsWith("/api/network-settings") && response.request().method() === "POST");
    await allow.check();
    assert.equal((await save).status(), 200);
    await page.reload();
    await startupUpdate();
    assert.deepEqual(external, []);
});

test("#1591 Not now does not start networking when another window already saved OK", browserTestOptions, async (t) => {
    const previous = process.env.WGSEXTRACT_GUI_AUTO_RUN_SETUP;
    process.env.WGSEXTRACT_GUI_AUTO_RUN_SETUP = "1";
    t.after(() => {
        if (previous === undefined) delete process.env.WGSEXTRACT_GUI_AUTO_RUN_SETUP;
        else process.env.WGSEXTRACT_GUI_AUTO_RUN_SETUP = previous;
    });
    const fixture = await browserFixture(t);
    if (!fixture) return;
    const { page, external, setupCalls, updates } = fixture;
    const saved = await page.request.post(new URL("/api/network-settings", page.url()).href, {
        headers: { "x-gfc-token": "browser-consent-test" },
        data: { consent: "accepted" },
    });
    assert.equal(saved.ok(), true);
    await page.getByRole("button", { name: "Not now" }).click();
    await page.getByRole("combobox", { name: /^Network mode/ }).waitFor();
    // The Setup card above can still change height as the page settles, moving the toggle under the click.
    const picker = page.locator("[data-locale-picker]");
    for (let attempt = 0; attempt < 5 && !(await picker.isVisible()); attempt++) {
        await page.waitForLoadState("networkidle");
        const standardOptions = page.getByRole("button", { name: "Standard UI Options", expanded: false });
        if (await standardOptions.isVisible()) {
            await standardOptions.click();
        }
        await picker.waitFor({ timeout: 1_000 }).catch(() => {});
    }
    // A connection-cost refresh can re-render the page between choosing and its change event; send it again then.
    let localized;
    for (let attempt = 0; attempt < 3 && !localized; attempt++) {
        const response = page.waitForResponse((candidate) => candidate.url().endsWith("/api/manifest?locale=en"), { timeout: 2_000 }).catch(() => undefined);
        if (attempt === 0) await picker.selectOption("en");
        else await picker.dispatchEvent("change");
        localized = await response;
    }
    assert.equal(localized?.status(), 200);
    await page.waitForLoadState("networkidle");
    assert.deepEqual({ external, setupCalls, updates: await updates() }, { external: [], setupCalls: [], updates: [] });
});

test("#1591 a completed installation's previous effective startup preference survives migration", async (t) => {
    t.mock.method(systemNetworkCost, "detect", async () => "unknown");
    await isolatedRoot(t);
    const file = appSettingsPath();
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, JSON.stringify({ privacyMode: true }));
    await migrateNetworkSettingsAfterCompletedSetup();
    assert.deepEqual(await readNetworkSettings(), { consent: "accepted", allowUpdateChecks: false, mode: "automatic", detectedCost: "unknown" });
    assert.equal("privacyMode" in JSON.parse(await readFile(file, "utf8")), false);
    await writeFile(file, "{}");
    await migrateNetworkSettingsAfterCompletedSetup();
    assert.equal((await readNetworkSettings()).allowUpdateChecks, true);
    await writeFile(file, JSON.stringify({ networkConsent: "deferred" }));
    await migrateNetworkSettingsAfterCompletedSetup();
    assert.equal((await readNetworkSettings()).consent, "deferred");
});

test("v0.9.0's launch-check setting carries over as Allow check for updates, and Privacy mode reads as unchecked", async (t) => {
    t.mock.method(systemNetworkCost, "detect", async () => "unknown");
    await isolatedRoot(t);
    const file = appSettingsPath();
    await mkdir(path.dirname(file), { recursive: true });
    for (const [saved, allowed] of [[{ checkForUpdatesAtLaunch: true }, true], [{ checkForUpdatesAtLaunch: false }, false], [{ checkForUpdatesAtLaunch: true, privacyMode: true }, false]]) {
        await writeFile(file, JSON.stringify({ networkConsent: "accepted", ...saved }));
        assert.equal((await readNetworkSettings()).allowUpdateChecks, allowed, JSON.stringify(saved));
        await saveNetworkSettings({ mode: "low" });
        const written = JSON.parse(await readFile(file, "utf8"));
        assert.deepEqual([written.checkForUpdatesAtLaunch, written.networkMode, "privacyMode" in written], [allowed, "low", false]);
    }
    await saveNetworkSettings({ allowUpdateChecks: true });
    assert.equal((await readNetworkSettings()).allowUpdateChecks, true);
});

test("#1591 metered first launch defers setup, reports Low in Settings, and runs the CLI in Low", browserTestOptions, async (t) => {
    const fixture = await browserFixture(t, { cost: "constrained", cli: true });
    if (!fixture) return;
    const { page, external, setupCalls, startupUpdate } = fixture;
    await page.getByRole("button", { name: "OK", exact: true }).click();
    await startupUpdate();
    await page.locator("[data-network-settings][data-effective-network-mode='low']").waitFor();
    const mode = page.getByRole("combobox", { name: /^Network mode/ });
    assert.equal(await mode.inputValue(), "automatic");
    assert.deepEqual({ external, setupCalls }, { external: [], setupCalls: [] });

    const run = await page.request.post(new URL("/api/run/stream", page.url()).href, {
        headers: { "x-gfc-token": "browser-consent-test" },
        data: {
            action: { pageID: "home", sectionID: "main", actionID: "inspect" },
            context: { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} },
        },
    });
    assert.equal(run.status(), 200);
    assert.match(await run.text(), /CLI_NETWORK_LOW/);

    const saved = page.waitForResponse((response) => response.url().endsWith("/api/network-settings") && response.request().method() === "POST");
    await mode.selectOption("off");
    assert.equal((await saved).status(), 200);
    await page.locator("[data-network-settings][data-effective-network-mode='off']").waitFor();
    assert.equal(await mode.inputValue(), "off");
    await page.getByRole("status").filter({ hasText: "NETWORK OFF" }).waitFor();
    const persisted = await page.request.get(new URL("/api/network-settings", page.url()).href, {
        headers: { "x-gfc-token": "browser-consent-test" },
    });
    assert.equal((await persisted.json()).mode, "off");
});

test("#1591 maps local OS cost signals, not connectivity, to constrained", async () => {
    const cases = [
        ["darwin", [["true false", "constrained"], ["false true", "constrained"], ["false false", "unconstrained"], ["", "unknown"]]],
        ["win32", [["Fixed False", "constrained"], ["Variable False", "constrained"], ["Unrestricted True", "constrained"], ["Unrestricted False", "unconstrained"], ["Unknown False", "unknown"]]],
        ["linux", [
            ["GENERAL.TYPE:wifi\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:yes (guessed)", "constrained"],
            ["GENERAL.TYPE:ethernet\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:no", "unconstrained"],
            ["GENERAL.TYPE:loopback\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:no\n\nGENERAL.TYPE:wifi\nGENERAL.STATE:30 (disconnected)\nGENERAL.METERED:yes", "unknown"],
        ]],
    ];
    for (const [platform, signals] of cases) {
        for (const [output, expected] of signals) {
            const detect = createNetworkCostDetector(platform, async (executable, args) => {
                if (platform === "win32") {
                    assert.equal(executable, "powershell.exe");
                    assert.deepEqual(args.slice(0, 6), ["-NoLogo", "-NoProfile", "-NonInteractive", "-InputFormat", "None", "-Command"]);
                }
                return output;
            }, "/native");
            assert.equal(await detect(), expected, `${platform}: ${output}`);
        }
    }
    assert.equal(await createNetworkCostDetector("linux", async () => { throw new Error("NetworkManager unavailable"); })(), "unknown");
});

test("#1591 an unmetered interface cannot hide another active interface's unknown cost", async () => {
    const output = (cost) => [
        "GENERAL.TYPE:bridge\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:no",
        "GENERAL.TYPE:wifi\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:unknown",
        `GENERAL.TYPE:ethernet\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:${cost}`,
    ].join("\n\n");
    assert.equal(await createNetworkCostDetector("linux", async () => output("no"))(), "unknown");
    assert.equal(await createNetworkCostDetector("linux", async () => output("yes"))(), "constrained");
});

test("#1591 the lifecycle walkthrough confirms manual setup on an unknown-cost connection", browserTestOptions, async (t) => {
    const fixture = await browserFixture(t, { cost: "unknown" });
    if (!fixture) return;
    const { page, setupCalls } = fixture;
    const prompt = page.getByRole("button", { name: "OK", exact: true });

    await completeLifecycleSetup(page, prompt);

    assert.equal(setupCalls.length, 1);
    // The save lands before the final re-render; the banner must then go.
    await page.locator(".setup-global-banner").waitFor({ state: "detached" });
});

test("#1591 unavailable OS detection leaves bulk startup transfers opt-in", async () => {
    const detectedCost = await createNetworkCostDetector("darwin", async () => "false false")();
    const settings = { consent: "accepted", allowUpdateChecks: true, mode: "automatic", detectedCost };
    assert.equal(effectiveNetworkMode(settings), "low");
    assert.equal(networkAllowed(settings, "startup-setup"), false);
    assert.equal(networkAllowed(settings, "startup-download"), false);
    assert.equal(networkAllowed({ ...settings, mode: "full" }, "startup-setup"), true);
});

test("#2187 real render() keeps #app inert during pre-commit switch and preserves overlay inert on failure", browserTestOptions, async (t) => {
    const fixture = await browserFixture(t);
    if (!fixture) return;
    const { page } = fixture;
    await page.getByRole("button", { name: "OK", exact: true }).click();
    await page.waitForFunction(() => document.querySelector("#app")?.dataset.state === "ready");

    let releaseLoad;
    let pauseNextLoad = true;
    await page.route("**/api/path/pick", (route) => route.fulfill({ json: { path: "/fake-bundle-b" } }));
    await page.route("**/api/bundle/load", async (route) => {
        if (pauseNextLoad) {
            pauseNextLoad = false;
            await new Promise((resolve) => { releaseLoad = resolve; });
        }
        await route.fulfill({ status: 400, json: { error: "Invalid bundle manifest." } });
    });

    const startPausedSwitch = async () => {
        pauseNextLoad = true;
        const loadStarted = page.waitForRequest((req) => req.url().endsWith("/api/bundle/load"));
        await page.evaluate(() => window.dispatchEvent(new Event("wgsextract-gui-load-bundle")));
        await loadStarted;
    };
    const failPausedSwitch = async () => {
        releaseLoad();
        await page.waitForFunction(() => document.querySelector("#app")?.dataset.bundleSwitching === undefined);
    };

    // Start a bundle switch and pause inside /api/bundle/load (pre-commit window).
    await startPausedSwitch();

    // Trigger the REAL render() via scheduleRender() while /api/bundle/load is still in flight.
    const preCommitState = await page.evaluate(async () => {
        const { scheduleRender } = await import("/client/rerender.js");
        await new Promise((resolve) => {
            window.addEventListener("wgsextract-gui-rendered", () => resolve(), { once: true });
            scheduleRender();
        });
        const app = document.querySelector("#app");
        const status = document.querySelector("#bundle-switch-status");
        const style = getComputedStyle(app);
        return {
            inert: app.inert,
            ariaBusy: app.getAttribute("aria-busy"),
            switching: app.dataset.bundleSwitching,
            state: app.dataset.state,
            statusText: status?.textContent ?? "",
            pointerEvents: style.pointerEvents,
            cursor: style.cursor,
        };
    });
    assert.equal(preCommitState.inert, true, "real render() must keep #app inert during pre-commit window");
    assert.equal(preCommitState.ariaBusy, "true");
    assert.equal(preCommitState.switching, "true");
    assert.equal(preCommitState.state, "switching");
    assert.match(preCommitState.statusText, /Loading bundle/);
    assert.notEqual(preCommitState.pointerEvents, "none");
    assert.equal(preCommitState.cursor, "progress");

    // Failing /api/bundle/load before commit clears the switching UI and status region.
    await failPausedSwitch();
    const afterFail = await page.evaluate(() => ({
        inert: document.querySelector("#app")?.inert,
        state: document.querySelector("#app")?.dataset.state,
        statusText: document.querySelector("#bundle-switch-status")?.textContent ?? "",
    }));
    assert.equal(afterFail.inert, false);
    assert.equal(afterFail.state, "ready");
    assert.equal(afterFail.statusText, "");

    // (c) Open a result card overlay (sets #app.inert = true), then fail a pre-commit bundle switch:
    // #app must remain inert behind the still-open result card, and #bundle-switch-status stays outside inert.
    await page.route("**/api/result/card", (route) => route.fulfill({
        json: { name: "example.card.html", path: "example.card.html", html: "<p>Card</p>" },
    }));
    await page.route("**/viewer", (route) => route.fulfill({ contentType: "text/html", body: "<p>Viewer</p>" }));
    const openCard = async () => {
        await page.evaluate(async () => {
            const { openResultCard } = await import("/client/result-card-dialog.js");
            await openResultCard("example.card.html", {});
        });
        await page.locator(".result-card-backdrop").waitFor();
    };
    await openCard();
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), true);
    assert.equal(await page.evaluate(() => document.querySelector("#bundle-switch-status")?.inert), false);

    const secondLoad = page.waitForResponse((res) => res.url().endsWith("/api/bundle/load"));
    await page.evaluate(() => window.dispatchEvent(new Event("wgsextract-gui-load-bundle")));
    await secondLoad;
    await page.waitForFunction(() => document.querySelector("#app")?.dataset.bundleSwitching === undefined);
    assert.equal(
        await page.evaluate(() => document.querySelector("#app")?.inert),
        true,
        "failed pre-commit bundle switch must preserve the open result card overlay's inert lock on #app",
    );

    // Closing the result card restores #app interactivity.
    await page.keyboard.press("Escape");
    await page.locator(".result-card-backdrop").waitFor({ state: "detached" });
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), false);

    // (a) Overlay open -> start switch -> close overlay during load -> load fails -> #app is NOT inert.
    await openCard();
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), true);
    await startPausedSwitch();
    await page.keyboard.press("Escape");
    await page.locator(".result-card-backdrop").waitFor({ state: "detached" });
    assert.equal(
        await page.evaluate(() => document.querySelector("#app")?.inert),
        true,
        "closing a result card during /api/bundle/load must keep #app inert until the switch finishes",
    );
    await failPausedSwitch();
    assert.equal(
        await page.evaluate(() => document.querySelector("#app")?.inert),
        false,
        "failing /api/bundle/load after closing a result card during load must not leave #app inert",
    );

    // Same close-during-load guarantee for the gene page and genome viewer overlays.
    await page.evaluate(async () => {
        const { openGenePage } = await import("/client/gene-page.js");
        openGenePage(document.querySelector("#app"));
    });
    await page.locator(".gene-page-shell").waitFor();
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), true);
    await startPausedSwitch();
    await page.locator("[data-gene-close]").click();
    await page.locator(".gene-page-shell").waitFor({ state: "detached" });
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), true);
    await failPausedSwitch();
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), false);

    await page.evaluate(async () => {
        const { openGenomeViewer } = await import("/client/genome-viewer-launcher.js");
        openGenomeViewer("en", { viewerStrings: { back: "Back" } }, document.querySelector("#app"));
    });
    await page.locator(".genome-viewer-shell").waitFor();
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), true);
    await startPausedSwitch();
    await page.locator(".genome-viewer-close").click();
    await page.locator(".genome-viewer-shell").waitFor({ state: "detached" });
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), true);
    await failPausedSwitch();
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), false);

    // (b) Switch starts -> open overlay during load -> load fails -> #app stays inert behind the open modal.
    await startPausedSwitch();
    await openCard();
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), true);
    await failPausedSwitch();
    assert.equal(
        await page.evaluate(() => document.querySelector("#app")?.inert),
        true,
        "failing /api/bundle/load after opening a result card during load must keep #app inert behind the modal",
    );
    await page.keyboard.press("Escape");
    await page.locator(".result-card-backdrop").waitFor({ state: "detached" });
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), false);

    // Mirror case for gene page opened during load.
    await startPausedSwitch();
    await page.evaluate(async () => {
        const { openGenePage } = await import("/client/gene-page.js");
        openGenePage(document.querySelector("#app"));
    });
    await page.locator(".gene-page-shell").waitFor();
    await failPausedSwitch();
    assert.equal(
        await page.evaluate(() => document.querySelector("#app")?.inert),
        true,
        "failing /api/bundle/load after opening gene page during load must keep #app inert behind the page",
    );
    await page.locator("[data-gene-close]").click();
    await page.locator(".gene-page-shell").waitFor({ state: "detached" });
    assert.equal(await page.evaluate(() => document.querySelector("#app")?.inert), false);
});
