import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const nextRoot = fileURLToPath(new URL("..", import.meta.url));
const viteBin = path.join(nextRoot, "node_modules", "vite", "bin", "vite.js");

function createUntaggedGitRepo(branch) {
  const repoDir = mkdtempSync(path.join(os.tmpdir(), "wgse-dev-build-git-"));
  const gitEnv = {
    ...process.env,
    GIT_CONFIG_NOSYSTEM: "1",
    GIT_AUTHOR_NAME: "Test",
    GIT_AUTHOR_EMAIL: "test@example.invalid",
    GIT_COMMITTER_NAME: "Test",
    GIT_COMMITTER_EMAIL: "test@example.invalid",
  };
  delete gitEnv.GIT_DIR;
  delete gitEnv.GIT_WORK_TREE;
  delete gitEnv.GIT_INDEX_FILE;
  const git = (args) =>
    execFileSync("git", args, {
      cwd: repoDir,
      env: gitEnv,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
    }).trim();
  try {
    git(["init", "-q", "-b", branch]);
    git(["-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "fixture"]);
    const sha = git(["rev-parse", "HEAD"]);
    return {
      repoDir,
      sha,
      env: {
        GIT_DIR: path.join(repoDir, ".git"),
        GIT_WORK_TREE: repoDir,
      },
    };
  } catch (error) {
    rmSync(repoDir, { recursive: true, force: true });
    throw error;
  }
}

async function buildBundle(t, outDir, env) {
  const child = spawn(process.execPath, [viteBin, "build", "--outDir", outDir, "--logLevel", "error"], {
    cwd: nextRoot,
    env: { ...process.env, ...env },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let logs = "";
  child.stdout.on("data", (chunk) => {
    logs += String(chunk);
  });
  child.stderr.on("data", (chunk) => {
    logs += String(chunk);
  });
  const onAbort = () => child.kill("SIGTERM");
  t.signal.addEventListener("abort", onAbort, { once: true });
  try {
    const [code, signal] = await once(child, "exit");
    assert.equal(signal, null, `vite build killed by ${signal}:\n${logs}`);
    assert.equal(code, 0, `vite build exited ${code}:\n${logs}`);
  } finally {
    t.signal.removeEventListener("abort", onAbort);
  }
}

test(
  "real dev vite build renders pinned yellow bar, preserves build-time timestamp across restarts, ticks live under fake clock, reserves bottom padding, and shows on remote sign-in",
  { timeout: 90_000 },
  async (t) => {
    const devDir = mkdtempSync(path.join(os.tmpdir(), "wgse-dev-build-bar-"));
    t.after(() => rmSync(devDir, { recursive: true, force: true }));
    // Use an isolated untagged Git repo so the test stays deterministic even on release-tagged CI checkouts.
    const fixtureGit = createUntaggedGitRepo("topic/test-dev-bar");
    try {
      await buildBundle(t, devDir, {
        ...fixtureGit.env,
        WGSE_DEV_BUILD: "1",
        WGSE_BUILD_BRANCH: "topic/test-dev-bar",
      });
    } finally {
      rmSync(fixtureGit.repoDir, { recursive: true, force: true });
    }

    const url = await startPreview(t, ["--bundle-dir", devDir, "--mock-speed", "10"]);
    const browser = await launchBrowser(t);
    const viewport = { width: 1280, height: 800 };

    const page = await browser.newPage({ viewport });
    await page.goto(`${url}/next/`);
    const bar = page.getByTestId("dev-build-bar");
    await bar.waitFor();

    const title = await bar.getAttribute("title");
    assert.ok(title, "Expected title tooltip with full SHA and ISO build timestamp");
    const titleMatch = title.match(/^topic\/test-dev-bar @ ([0-9a-f]{40}) \(([^)]+)\)$/);
    assert.ok(titleMatch, `Unexpected dev-build-bar tooltip: ${title}`);
    const [, fullSha, builtAtIso] = titleMatch;
    assert.equal(fullSha, fixtureGit.sha);
    const builtAtMs = Date.parse(builtAtIso);
    assert.ok(Number.isFinite(builtAtMs), `Invalid ISO timestamp in tooltip: ${builtAtIso}`);

    const left = bar.locator(".dev-build-bar-left");
    const right = bar.locator(".dev-build-bar-right");
    const leftText = (await left.textContent())?.trim() ?? "";
    const rightText = (await right.textContent())?.trim() ?? "";
    assert.match(leftText, /^topic\/test-dev-bar - [0-9a-f]{7,}$/, `Unexpected left dev build bar text: ${leftText}`);
    assert.match(
      rightText,
      /^.+ - \d{4}-\d{2}-\d{2} \d{2}:\d{2}(?: \S+)?$/,
      `Unexpected right dev build bar text: ${rightText}`
    );
    const shortSha = leftText.split(" - ")[1];
    assert.ok(fullSha.startsWith(shortSha), `Expected ${fullSha} to start with ${shortSha}`);

    const styles = await bar.evaluate((element) => {
      const barStyle = globalThis.getComputedStyle(element);
      const bodyStyle = globalThis.getComputedStyle(document.body);
      return {
        position: barStyle.position,
        display: barStyle.display,
        justifyContent: barStyle.justifyContent,
        height: barStyle.height,
        backgroundColor: barStyle.backgroundColor,
        color: barStyle.color,
        borderTopColor: barStyle.borderTopColor,
        bodyPaddingBottom: bodyStyle.paddingBottom,
      };
    });
    assert.equal(styles.position, "fixed");
    assert.equal(styles.display, "flex");
    assert.equal(styles.justifyContent, "space-between");
    assert.equal(styles.height, "22px");
    assert.equal(styles.backgroundColor, "rgb(250, 204, 21)");
    assert.equal(styles.color, "rgb(28, 25, 23)");
    assert.equal(styles.borderTopColor, "rgb(202, 138, 4)");
    assert.equal(styles.bodyPaddingBottom, "22px");

    const barBox = await bar.boundingBox();
    const leftBox = await left.boundingBox();
    const rightBox = await right.boundingBox();
    const appBox = await page.locator(".app").boundingBox();
    assert.ok(
      barBox && leftBox && rightBox && appBox,
      "Expected bounding boxes for dev bar, left/right spans, and .app"
    );
    assert.equal(Math.round(barBox.height), 22);
    assert.equal(Math.round(barBox.y + barBox.height), viewport.height);
    assert.ok(
      rightBox.x > leftBox.x + leftBox.width,
      `Expected right span left (${rightBox.x}) to be right of left span right (${leftBox.x + leftBox.width})`
    );
    assert.ok(leftBox.x - barBox.x <= 20, `Expected left span near left edge, got offset ${leftBox.x - barBox.x}`);
    assert.ok(
      barBox.x + barBox.width - (rightBox.x + rightBox.width) <= 20,
      `Expected right span near right edge, got offset ${barBox.x + barBox.width - (rightBox.x + rightBox.width)}`
    );
    assert.ok(
      appBox.y + appBox.height <= barBox.y + 0.5,
      `Expected .app bottom (${appBox.y + appBox.height}) not to overlap dev bar top (${barBox.y})`
    );
    await assertMainFits(page);
    await page.close();

    // Serving the same prebuilt bundle from a fresh server instance keeps the original build-time timestamp.
    const secondUrl = await startPreview(t, ["--bundle-dir", devDir, "--mock-speed", "10"]);
    const secondPage = await browser.newPage({ viewport });
    await secondPage.goto(`${secondUrl}/next/`);
    const secondBar = secondPage.getByTestId("dev-build-bar");
    await secondBar.waitFor();
    assert.equal(
      await secondBar.getAttribute("title"),
      title,
      "Static --bundle-dir server must preserve build-time metadata rather than re-synthesizing at serve time"
    );
    await secondPage.close();

    // Live age ticking under Playwright fake clock (pauseAt -> fastForward -> resume).
    const clockPage = await browser.newPage({ viewport });
    await clockPage.clock.pauseAt(new Date(builtAtMs + 10_000));
    await clockPage.goto(`${url}/next/`);
    const clockBar = clockPage.getByTestId("dev-build-bar");
    await clockBar.waitFor();
    const clockRight = clockBar.locator(".dev-build-bar-right");
    assert.match((await clockRight.textContent())?.trim() ?? "", /^just now - \d{4}-\d{2}-\d{2} \d{2}:\d{2}/);

    await clockPage.clock.fastForward("04:00");
    await clockPage.waitForFunction(() => {
      const el = document.querySelector('[data-testid="dev-build-bar"] .dev-build-bar-right');
      return Boolean(el?.textContent?.trim().startsWith("4m ago - "));
    });

    await clockPage.clock.fastForward("02:15:00");
    await clockPage.waitForFunction(() => {
      const el = document.querySelector('[data-testid="dev-build-bar"] .dev-build-bar-right');
      return Boolean(el?.textContent?.trim().startsWith("2h 19m ago - "));
    });

    await clockPage.clock.resume();
    await clockPage.close();

    // Also renders on the RemoteSignIn screen without overlapping it.
    const remotePage = await browser.newPage({ viewport: { width: 390, height: 844 } });
    await remotePage.route(
      (reqUrl) => reqUrl.origin === url && (reqUrl.pathname === "/next/" || reqUrl.pathname === "/sign-in"),
      async (route) => {
        if (route.request().resourceType() !== "document") return route.continue();
        const response = await route.fetch();
        const html = (await response.text()).replace(
          '<meta name="gfc-api-token" content="">',
          '<meta name="gfc-api-token" content=""><meta name="wgse-remote-access" content="1">'
        );
        await route.fulfill({ response, body: html });
      }
    );
    await remotePage.route("**/api/remote-access/status", (route) =>
      route.fulfill({ json: { enabled: true, authenticated: false, hostName: "dev-host" } })
    );
    await remotePage.goto(`${url}/next/`);
    await remotePage.locator(".remote-signin-shell").waitFor();
    const remoteBar = remotePage.getByTestId("dev-build-bar");
    await remoteBar.waitFor();
    const remoteBarBox = await remoteBar.boundingBox();
    const signinBox = await remotePage.locator(".remote-signin-shell").boundingBox();
    assert.ok(remoteBarBox && signinBox);
    assert.ok(
      signinBox.y + signinBox.height <= remoteBarBox.y + 0.5,
      `Expected RemoteSignIn bottom (${signinBox.y + signinBox.height}) not to overlap dev bar top (${remoteBarBox.y})`
    );
    await remotePage.close();
  }
);

test(
  "real release vite build (WGSE_RELEASE_BUILD=1) dead-code-eliminates dev build bar from emitted JS and renders zero bar or padding",
  { timeout: 90_000 },
  async (t) => {
    const releaseDir = mkdtempSync(path.join(os.tmpdir(), "wgse-release-build-bar-"));
    t.after(() => rmSync(releaseDir, { recursive: true, force: true }));
    await buildBundle(t, releaseDir, { WGSE_RELEASE_BUILD: "1" });

    const assetsDir = path.join(releaseDir, "assets");
    const jsFiles = readdirSync(assetsDir).filter((name) => name.endsWith(".js"));
    assert.ok(jsFiles.length > 0, "Expected emitted JS bundles in release build");
    const forbidden =
      /dev-build-bar|Development build info|formatDevBuildLabel|formatDevBuildLeft|formatDevBuildRight|formatBuildAge|formatBuildDatetime/;
    for (const file of jsFiles) {
      const code = readFileSync(path.join(assetsDir, file), "utf8");
      assert.equal(forbidden.test(code), false, `Release JS bundle ${file} must not contain dev build bar code`);
    }

    const url = await startPreview(t, ["--bundle-dir", releaseDir, "--mock-speed", "10"]);
    const browser = await launchBrowser(t);
    const viewport = { width: 1280, height: 800 };
    const page = await browser.newPage({ viewport });
    await page.goto(`${url}/next/`);
    await page.getByRole("main").waitFor();

    assert.equal(await page.getByTestId("dev-build-bar").count(), 0);
    const bodyPaddingBottom = await page.evaluate(() => globalThis.getComputedStyle(document.body).paddingBottom);
    assert.equal(bodyPaddingBottom, "0px");
    const appBox = await page.locator(".app").boundingBox();
    assert.ok(appBox);
    assert.equal(Math.round(appBox.height), viewport.height);
    await page.close();
  }
);

test(
  "Vite dev server mode renders dev build bar directly from vite.config.js define",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(
      t,
      ["--mock-speed", "10"],
      {},
      { dev: true, env: { WGSE_DEV_BUILD: "1", WGSE_BUILD_BRANCH: "topic/vite-dev-bar" } }
    );
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.goto(`${url}/next/`);
    const bar = page.getByTestId("dev-build-bar");
    await bar.waitFor();
    assert.match(
      (await bar.locator(".dev-build-bar-left").textContent())?.trim() ?? "",
      /^topic\/vite-dev-bar - [0-9a-f]{7,}$/
    );
    assert.match(
      (await bar.locator(".dev-build-bar-right").textContent())?.trim() ?? "",
      /^.+ - \d{4}-\d{2}-\d{2} \d{2}:\d{2}(?: \S+)?$/
    );
    await page.close();
  }
);
