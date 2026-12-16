import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { inflateSync } from "node:zlib";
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

    // 1. Over a full-viewport max-z-index overlay, the Top Layer popover dev bar stays on top and clickable.
    await page.evaluate(() => {
      const overlay = document.createElement("div");
      overlay.dataset.testid = "full-screen-overlay";
      overlay.style.cssText = "position:fixed;inset:0;z-index:2147483647;background:rgba(0,0,0,0.6);";
      document.body.append(overlay);
      const barEl = document.querySelector('[data-testid="dev-build-bar"]');
      globalThis.__devBarClicked = false;
      barEl?.addEventListener(
        "click",
        () => {
          globalThis.__devBarClicked = true;
        },
        { once: true }
      );
    });
    const overlayHitInBar = await page.evaluate(() => {
      const barEl = document.querySelector('[data-testid="dev-build-bar"]');
      if (!barEl) return false;
      const r = barEl.getBoundingClientRect();
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return Boolean(hit && barEl.contains(hit));
    });
    assert.equal(overlayHitInBar, true, "Expected Top Layer dev bar to sit above max z-index overlays");
    await bar.click();
    assert.equal(
      await page.evaluate(() => globalThis.__devBarClicked),
      true,
      "Expected Top Layer dev bar to receive real clicks over max z-index overlays"
    );
    await page.evaluate(() => document.querySelector('[data-testid="full-screen-overlay"]')?.remove());

    // 2. When a tall modal <dialog> opens via showModal(), the yellow dev bar teleports inside the
    // topmost modal's non-inert subtree + re-promotes in the Top Layer above both dialog and ::backdrop,
    // stays full unoccluded yellow, receives REAL user clicks on buttons inside it while the modal is open,
    // restores cleanly on close AND on direct DOM removal of an open modal, and the dialog clears the bar.
    await page.evaluate(() => {
      const barEl = document.querySelector('[data-testid="dev-build-bar"]');
      globalThis.__devBarButtonClicks = 0;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.dataset.testid = "dev-bar-annotate";
      btn.textContent = "Annotate";
      btn.style.cssText = "font:inherit;padding:0 6px;height:18px;border:1px solid #854d0e;background:#fef08a;";
      btn.addEventListener("click", () => {
        globalThis.__devBarButtonClicks += 1;
      });
      barEl?.append(btn);

      const dlg = document.createElement("dialog");
      dlg.className = "library-dialog";
      dlg.dataset.testid = "tall-test-modal";
      dlg.innerHTML = `<div style="height: 2000px; padding: 16px;">Tall modal content</div>`;
      document.body.append(dlg);
      dlg.showModal();
    });
    const tallModal = page.getByTestId("tall-test-modal");
    await tallModal.waitFor();
    const annotateBtn = page.getByTestId("dev-bar-annotate");
    const modalLayerCheck = await page.evaluate(() => {
      const barEl = document.querySelector('[data-testid="dev-build-bar"]');
      const dlgEl = document.querySelector('[data-testid="tall-test-modal"]');
      const btnEl = document.querySelector('[data-testid="dev-bar-annotate"]');
      if (!barEl || !dlgEl || !btnEl) return null;
      const barRect = barEl.getBoundingClientRect();
      const dlgRect = dlgEl.getBoundingClientRect();
      const btnRect = btnEl.getBoundingClientRect();
      const hitBtn = document.elementFromPoint(btnRect.left + btnRect.width / 2, btnRect.top + btnRect.height / 2);
      return {
        popoverOpen: barEl.matches(":popover-open"),
        insideModal: dlgEl.contains(barEl),
        hitIsButton: hitBtn === btnEl,
        barRect: {
          left: barRect.left,
          top: barRect.top,
          bottom: barRect.bottom,
          width: barRect.width,
          height: barRect.height,
        },
        dlgRect: { top: dlgRect.top, bottom: dlgRect.bottom, height: dlgRect.height },
      };
    });
    assert.ok(modalLayerCheck, "Expected dev bar, annotate button, and tall test modal rects");
    assert.equal(modalLayerCheck.popoverOpen, true, "Expected dev build bar to stay :popover-open above modal");
    assert.equal(modalLayerCheck.insideModal, true, "Expected dev build bar to reparent inside open modal subtree");
    assert.equal(modalLayerCheck.hitIsButton, true, "Expected dev bar button to be top-most hit target above modal");
    assert.ok(
      modalLayerCheck.dlgRect.bottom <= modalLayerCheck.barRect.top + 0.5,
      `Expected modal dialog bottom (${modalLayerCheck.dlgRect.bottom}) to clear dev bar top (${modalLayerCheck.barRect.top})`
    );
    // Real user click on a button inside the dev bar WHILE the modal dialog is open.
    await annotateBtn.click();
    assert.equal(
      await page.evaluate(() => globalThis.__devBarButtonClicks),
      1,
      "Expected real click on button inside dev bar to succeed while modal <dialog> is open"
    );
    // Sample a single pixel on the bar's center gap (between left/right text) to prove it paints full
    // unoccluded #facc15 yellow on top of the open modal dialog's ::backdrop.
    const sampleX = Math.floor(modalLayerCheck.barRect.left + modalLayerCheck.barRect.width / 2);
    const sampleY = Math.floor(modalLayerCheck.barRect.top + modalLayerCheck.barRect.height / 2);
    const pixelPng = await page.screenshot({ clip: { x: sampleX, y: sampleY, width: 1, height: 1 } });
    let off = 8;
    const idats = [];
    while (off < pixelPng.length) {
      const len = pixelPng.readUInt32BE(off);
      const type = pixelPng.subarray(off + 4, off + 8).toString("ascii");
      if (type === "IDAT") idats.push(pixelPng.subarray(off + 8, off + 8 + len));
      off += 12 + len;
    }
    const rawPixel = inflateSync(Buffer.concat(idats));
    const [r, g, b] = [rawPixel[1], rawPixel[2], rawPixel[3]];
    assert.ok(
      r >= 240 && g >= 180 && b <= 35,
      `Expected dev build bar to paint bright undimmed #facc15 yellow above open modal dialog backdrop, got rgb(${r}, ${g}, ${b})`
    );

    // Close modal WITHOUT removing it first -> dev bar returns inside its home anchor and stays clickable
    // while the closed <dialog> is still connected in the DOM; only then remove the dialog.
    await page.evaluate(() => {
      const dlg = document.querySelector('[data-testid="tall-test-modal"]');
      if (dlg instanceof globalThis.HTMLDialogElement && dlg.open) dlg.close();
    });
    await page.waitForFunction(() => {
      const anchor = document.querySelector(".dev-build-bar-anchor");
      const barEl = document.querySelector('[data-testid="dev-build-bar"]');
      const dlg = document.querySelector('[data-testid="tall-test-modal"]');
      return Boolean(anchor && barEl && dlg?.isConnected && anchor.contains(barEl) && !dlg.contains(barEl));
    });
    await annotateBtn.click();
    assert.equal(
      await page.evaluate(() => globalThis.__devBarButtonClicks),
      2,
      "Expected real click on button inside dev bar after closing modal while closed <dialog> remains connected"
    );
    await page.evaluate(() => document.querySelector('[data-testid="tall-test-modal"]')?.remove());

    // Reverse DOM-order sibling modals opened in the same synchronous task (B.showModal(); A.showModal();):
    // A is topmost in browser Top Layer, so dev bar must teleport into A first, then move to B when A closes!
    await page.evaluate(() => {
      const dlgA = document.createElement("dialog");
      dlgA.dataset.testid = "sibling-modal-a";
      dlgA.textContent = "Modal A";
      const dlgB = document.createElement("dialog");
      dlgB.dataset.testid = "sibling-modal-b";
      dlgB.textContent = "Modal B";
      document.body.append(dlgA, dlgB);
      dlgB.showModal();
      dlgA.showModal();
    });
    await page.waitForFunction(() => {
      const dlgA = document.querySelector('[data-testid="sibling-modal-a"]');
      const barEl = document.querySelector('[data-testid="dev-build-bar"]');
      return Boolean(dlgA && barEl && dlgA.contains(barEl));
    });
    await annotateBtn.click();
    assert.equal(
      await page.evaluate(() => globalThis.__devBarButtonClicks),
      3,
      "Expected dev bar button to be clickable inside topmost reverse-order modal A"
    );
    await page.evaluate(() => {
      const dlgA = document.querySelector('[data-testid="sibling-modal-a"]');
      if (dlgA instanceof globalThis.HTMLDialogElement && dlgA.open) dlgA.close();
    });
    await page.waitForFunction(() => {
      const dlgB = document.querySelector('[data-testid="sibling-modal-b"]');
      const barEl = document.querySelector('[data-testid="dev-build-bar"]');
      return Boolean(dlgB && barEl && dlgB.contains(barEl));
    });
    await annotateBtn.click();
    assert.equal(
      await page.evaluate(() => globalThis.__devBarButtonClicks),
      4,
      "Expected dev bar button to move to modal B and remain clickable after closing modal A"
    );
    await page.evaluate(() => {
      const dlgB = document.querySelector('[data-testid="sibling-modal-b"]');
      if (dlgB instanceof globalThis.HTMLDialogElement && dlgB.open) dlgB.close();
      document.querySelector('[data-testid="sibling-modal-a"]')?.remove();
      dlgB?.remove();
    });

    // Direct DOM removal of an open modal (without calling close()) must rescue dev bar cleanly.
    await page.evaluate(() => {
      const dlg = document.createElement("dialog");
      dlg.dataset.testid = "abrupt-modal";
      document.body.append(dlg);
      dlg.showModal();
    });
    await page.waitForFunction(() => {
      const dlg = document.querySelector('[data-testid="abrupt-modal"]');
      const barEl = document.querySelector('[data-testid="dev-build-bar"]');
      return Boolean(dlg && barEl && dlg.contains(barEl));
    });
    await page.evaluate(() => document.querySelector('[data-testid="abrupt-modal"]')?.remove());
    await annotateBtn.click();
    assert.equal(
      await page.evaluate(() => globalThis.__devBarButtonClicks),
      5,
      "Expected dev bar to be rescued and remain clickable after abrupt removal of open modal"
    );
    await page.evaluate(() => document.querySelector('[data-testid="dev-bar-annotate"]')?.remove());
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

    // Unmounting DevBuildBar while an external modal <dialog> is still open must leave zero stray bar nodes.
    const unmountResult = await page.evaluate(async () => {
      const mainSource = await fetch("/next/src/main.ts").then((r) => r.text());
      const svelteMatch = mainSource.match(/from\s+"([^"]*svelte[^"]*)"/);
      if (!svelteMatch) throw new Error("Could not resolve Vite svelte module URL");
      const [{ mount, unmount }, { default: DevBuildBar }] = await Promise.all([
        import(svelteMatch[1]),
        import("/next/src/components/DevBuildBar.svelte"),
      ]);
      const host = document.createElement("div");
      document.body.append(host);
      const beforeCount = document.querySelectorAll('[data-testid="dev-build-bar"]').length;
      const instance = mount(DevBuildBar, {
        target: host,
        props: {
          info: {
            branch: "topic/unmount-check",
            sha: "abcdef1234567890abcdef1234567890abcdef12",
            shortSha: "abcdef1",
            builtAt: new Date().toISOString(),
          },
        },
      });
      await new Promise((resolve) => globalThis.queueMicrotask(resolve));
      const externalModal = document.createElement("dialog");
      externalModal.dataset.testid = "surviving-modal";
      externalModal.textContent = "Surviving modal";
      document.body.append(externalModal);
      externalModal.showModal();
      await new Promise((resolve) => globalThis.queueMicrotask(resolve));
      const teleportedBeforeUnmount = [...externalModal.querySelectorAll('[data-testid="dev-build-bar"]')].some((el) =>
        el.textContent?.includes("topic/unmount-check")
      );
      await unmount(instance);
      const strayInModal = [...externalModal.querySelectorAll('[data-testid="dev-build-bar"]')].filter((el) =>
        el.textContent?.includes("topic/unmount-check")
      ).length;
      const strayInDocument = [...document.querySelectorAll('[data-testid="dev-build-bar"]')].filter((el) =>
        el.textContent?.includes("topic/unmount-check")
      ).length;
      const afterCount = document.querySelectorAll('[data-testid="dev-build-bar"]').length;
      externalModal.close();
      externalModal.remove();
      host.remove();
      return { beforeCount, afterCount, teleportedBeforeUnmount, strayInModal, strayInDocument };
    });
    assert.equal(unmountResult.teleportedBeforeUnmount, true, "Expected mounted DevBuildBar to teleport into modal");
    assert.equal(unmountResult.strayInModal, 0, "Expected zero stray bar nodes inside surviving open modal on unmount");
    assert.equal(unmountResult.strayInDocument, 0, "Expected zero stray bar nodes in document on unmount");
    assert.equal(
      unmountResult.afterCount,
      unmountResult.beforeCount,
      "Expected total dev-build-bar count to return to baseline after unmount"
    );
    await page.close();
  }
);
