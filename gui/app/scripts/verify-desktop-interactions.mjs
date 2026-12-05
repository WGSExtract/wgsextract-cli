import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { chromium } from "playwright";
import { parseTomlStrings } from "../dist/shared/localization.js";
import { configureOfflineVerification } from "./offline-verification-settings.mjs";

const { values } = parseArgs({ options: { out: { type: "string" }, chromium: { type: "string" } } });
if (!values.out) throw new Error("Usage: node gui/app/scripts/verify-desktop-interactions.mjs --out out/desktop [--chromium PATH]");
const output = path.resolve(values.out);
await mkdir(output, { recursive: true });
await configureOfflineVerification(output);
const portFile = path.join(output, "server-port");
await rm(portFile, { force: true });
const browser = await chromium.launch({ executablePath: values.chromium });
const server = spawn(process.execPath, [fileURLToPath(new URL("../dist/web/src/server/main.js", import.meta.url)), "--port", "0"], {
  env: { ...process.env, GFC_PORT_FILE: portFile },
  stdio: "inherit",
});
const serverStopped = once(server, "exit");
try {
  let base;
  for (let attempt = 0; attempt < 100; attempt++) {
    try {
      const port = Number(await readFile(portFile, "utf8"));
      if (port > 0) {
        base = `http://127.0.0.1:${port}`;
        break;
      }
    } catch (error) {
      if (error.code !== "ENOENT" || server.exitCode !== null) throw error;
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  assert.ok(base, "The local verification server must report its port");
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, locale: "en-US" });
  const externalRequests = [];
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === base) return route.continue();
    externalRequests.push(route.request().url());
    return route.abort();
  });
  await page.addInitScript(() => {
    localStorage.setItem("wgsextractGui.sidebarVisible", "false");
    window.__WGSEXTRACT_GUI_TAURI__ = true;
    window.__TAURI__ = {
      core: { invoke: async (command, args) => {
        if (command === "gfc_set_native_strings") {
          window.nativeStrings = args.strings;
          return;
        }
        if (command !== "gfc_update_check") throw new Error(`Unexpected Tauri command: ${command}`);
        window.updateChecks = (window.updateChecks ?? 0) + 1;
        if (window.updateChecks === 1) throw new Error("Offline update fixture");
        return { currentVersion: "1.0", availableVersion: "1.1", updateRid: 7 };
      } },
      event: { listen: async () => () => {} },
    };
  });
  let lowNetwork = false;
  let allowUpdateChecks = true;
  let networkReads = 0;
  await page.route("**/api/network-settings", (route) => {
    networkReads++;
    return route.fulfill({ json: {
      consent: "accepted", allowUpdateChecks, mode: lowNetwork ? "low" : "automatic", detectedCost: "unconstrained",
    } });
  });
  let firstManifest = true;
  await page.route("**/api/manifest", async (route) => {
    const response = await route.fetch();
    const bundle = await response.json();
    bundle.bundleState = { ...bundle.bundleState, uiMode: "advanced", selectedPageID: "fastq" };
    if (firstManifest) {
      firstManifest = false;
      bundle.autoRunSetup = false;
      bundle.bundleState.setupRun = null;
      bundle.networkSettings = { consent: "accepted", allowUpdateChecks: false, mode: "full", detectedCost: "unconstrained" };
    }
    await route.fulfill({ response, json: bundle });
  });
  const resumeImport = Promise.withResolvers();
  await page.route("**/client/events.js", async (route) => {
    await resumeImport.promise;
    await route.continue();
  }, { times: 1 });
  const fieldSelector = '[data-field-id="fastq_r1"]';
  await page.addInitScript((selector) => {
    window.addEventListener("wgsextract-gui-rendered", () => {
      const input = document.querySelector(selector);
      input.value = "/first-frame.fastq.gz";
      input.dispatchEvent(new Event("change", { bubbles: true }));
    }, { once: true });
  }, fieldSelector);
  const fieldSaves = [];
  const recordFieldSave = (request) => {
    if (new URL(request.url()).pathname === "/api/state/save") {
      fieldSaves.push(request.postDataJSON().state.fieldValues.fastq_r1);
    }
  };
  page.on("request", recordFieldSave);
  const redraw = () => page.evaluate(async () => {
    const { scheduleRender } = await import("/client/rerender.js");
    const rendered = new Promise((resolve) => window.addEventListener("wgsextract-gui-rendered", resolve, { once: true }));
    scheduleRender();
    await rendered;
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  });
  const expectFocus = (control) => control.and(page.locator(":focus")).waitFor({ timeout: 5000 });
  // #1792: input on the very first render must work without the deferred bindings.
  await Promise.all([
    page.waitForRequest("**/client/events.js"),
    page.waitForResponse("**/api/state/save", { timeout: 5000 }),
    page.goto(base),
  ]);
  const field = page.locator(fieldSelector);
  await redraw();
  assert.equal(await field.inputValue(), "/first-frame.fastq.gz");

  // #1791: the startup prompt has no opener; Escape should focus the Setup banner.
  const setupPrompt = page.getByRole("alertdialog", { name: "Setup" });
  const dismissSetup = setupPrompt.getByRole("button", { name: "Cancel" });
  const runSetupPrompt = setupPrompt.getByRole("button", { name: /Run Setup/ });
  const startSetup = page.locator("[data-setup-global-start]");
  await expectFocus(dismissSetup);
  await page.waitForFunction(() => !document.querySelector("[data-setup-prompt-run]")?.disabled);
  await page.keyboard.press("Shift+Tab");
  await expectFocus(runSetupPrompt);
  await redraw();
  await expectFocus(runSetupPrompt);
  await page.keyboard.press("Tab");
  await expectFocus(dismissSetup);
  await page.screenshot({ path: path.join(output, "initial-setup-focus.png") });
  await page.mouse.click(10, 100); // Clicking the backdrop must not let Tab escape.
  await page.keyboard.press("Tab");
  await expectFocus(runSetupPrompt);
  await page.keyboard.press("Escape");
  await setupPrompt.waitFor({ state: "detached" });
  await expectFocus(startSetup);

  await page.locator("[data-sidebar-toggle]").click();
  await page.locator(".sidebar").waitFor();
  resumeImport.resolve();
  await page.evaluate(async () => { await import("/client/events.js"); });
  await redraw();
  await redraw();
  await field.fill("");
  await Promise.all([page.waitForResponse("**/api/state/save"), field.press("Tab")]);
  await redraw();
  assert.deepEqual(fieldSaves, ["/first-frame.fastq.gz", ""], "One field save per change, including after repeated redraws");
  page.off("request", recordFieldSave);

  const headers = { "x-gfc-token": await page.locator('meta[name="gfc-api-token"]').getAttribute("content") };
  const { setupRevision } = await (await page.request.get(`${base}/api/manifest`, { headers })).json();
  const occupiedFolder = path.join(output, "occupied-workspace");
  await mkdir(occupiedFolder, { recursive: true });
  await writeFile(path.join(occupiedFolder, "keep.txt"), "Keep this file\n");
  const move = await page.request.post(`${base}/api/workspace-location/move`, { headers, data: { folder: occupiedFolder } });
  assert.match(await move.text(), /already has files/);
  const setupAfterMove = await page.request.post(`${base}/api/setup/stream`, { headers, data: { setupRevision, automatic: true } });
  assert.equal(setupAfterMove.status(), 403, "The rejected move must not stale the Setup context; offline automatic Setup is still denied");

  // The sidebar was opened while several renders were waiting for the deferred import.
  const sidebar = page.getByRole("separator", { name: "Resize sidebar" });
  const originalWidth = Number(await sidebar.getAttribute("aria-valuenow"));
  await sidebar.press("ArrowRight");
  assert.ok(Number(await sidebar.getAttribute("aria-valuenow")) > originalWidth);
  await sidebar.press("ArrowLeft");
  assert.equal(Number(await sidebar.getAttribute("aria-valuenow")), originalWidth);
  await page.locator("[data-sidebar-toggle]").click();
  await page.locator("#app.sidebar-hidden").waitFor();
  const splitter = page.getByRole("separator", { name: "Resize command output" });
  const original = Number(await splitter.getAttribute("aria-valuenow"));
  const box = await splitter.boundingBox();
  assert.ok(box);
  await page.mouse.move(box.x + 100, box.y + 3);
  await page.mouse.down();
  await page.mouse.move(box.x + 100, box.y - 56);
  await page.mouse.up();
  assert.ok(Number(await splitter.getAttribute("aria-valuenow")) > original);
  assert.ok((await splitter.boundingBox()).y < box.y - 40);
  const moved = Number(await splitter.getAttribute("aria-valuenow"));
  await splitter.press("ArrowUp");
  assert.ok(Number(await splitter.getAttribute("aria-valuenow")) > moved);
  await page.screenshot({ path: path.join(output, "collapsed-terminal.png") });
  for (const interruption of ["pointercancel", "blur"]) {
    const handle = await splitter.boundingBox();
    await page.mouse.move(handle.x + 100, handle.y + 3);
    await page.mouse.down();
    await page.locator("body.resizing-terminal").waitFor();
    if (interruption === "pointercancel") {
      await page.evaluate(() => window.dispatchEvent(new PointerEvent("pointercancel", { pointerId: 1 })));
    } else {
      await page.evaluate(() => window.dispatchEvent(new Event("blur")));
    }
    await page.locator("body.resizing-terminal").waitFor({ state: "detached" });
    const stoppedAt = await splitter.getAttribute("aria-valuenow");
    await page.mouse.move(handle.x + 100, handle.y - 56);
    await page.mouse.up();
    assert.equal(await splitter.getAttribute("aria-valuenow"), stoppedAt);
  }
  await splitter.press("End");
  assert.equal(await splitter.getAttribute("aria-valuenow"), await splitter.getAttribute("aria-valuemax"));
  const terminal = await page.locator(".terminal-panel").boundingBox();
  assert.ok(terminal.y + terminal.height <= 900, "The maximized pane must fit under the setup banner");
  await splitter.press("Home");

  const tooltipOwner = page.locator(".page-panel .tooltip").first();
  await tooltipOwner.focus();
  await page.getByRole("tooltip").waitFor();
  await redraw();
  await page.getByRole("tooltip").waitFor({ state: "detached" });

  await page.locator("[data-sidebar-toggle]").click();
  await page.evaluate(async () => {
    const { checkForUpdates } = await import("/client/tauri-updater.js");
    await checkForUpdates({ revealOnAvailable: true });
  });
  const retry = page.getByRole("button", { name: "Retry check" });
  await retry.waitFor();
  await page.screenshot({ path: path.join(output, "update-retry.png") });
  await retry.click();
  await page.locator("[data-update-download]").waitFor();
  assert.equal(await page.evaluate(() => window.updateChecks), 2);
  const updateToggle = page.locator("[data-update-toggle]");
  const updatePopover = page.locator("[data-update-popover]");
  await updatePopover.press("Escape");
  await page.waitForFunction(() => document.activeElement?.matches("[data-update-toggle]"));
  await updateToggle.click();
  await page.waitForFunction(() => document.activeElement?.matches("[data-update-popover]"));
  await updatePopover.locator("header").click();
  assert.equal(await updatePopover.count(), 1);
  await page.locator(".page-panel").click({ position: { x: 8, y: 8 } });
  await updatePopover.waitFor({ state: "detached" });

  lowNetwork = true;
  let setupRan = false;
  await page.route("**/api/setup/stream", (route) => {
    setupRan = true;
    assert.equal(route.request().postDataJSON().allowLargeDownload, true);
    return route.fulfill({ contentType: "application/x-ndjson", body: '{"type":"complete","result":{"status":"ok","results":[]}}\n' });
  });
  await startSetup.click();
  const confirmation = page.locator("[data-setup-download-confirmation]");
  await confirmation.waitFor();
  await page.screenshot({ path: path.join(output, "setup-confirmation.png") });
  await page.evaluate(async () => {
    const { runSetup } = await import("/client/operations-setup.js");
    await runSetup();
  });
  assert.equal(await confirmation.count(), 1);
  await confirmation.press("Escape");
  await confirmation.waitFor({ state: "detached" });
  assert.equal(setupRan, false);

  await page.locator("[data-run-setup]").click();
  await confirmation.waitFor();
  await page.route("**/api/path/pick", (route) => route.fulfill({ json: { path: "replacement-bundle" } }));
  await page.route("**/api/bundle/load", (route) => route.fulfill({ json: { bundleRootPath: "replacement-bundle" } }));
  const replaceBundle = async () => {
    await Promise.all([
      page.waitForResponse("**/api/manifest"),
      page.evaluate(() => window.dispatchEvent(new Event("wgsextract-gui-load-bundle"))),
    ]);
    await page.locator('[data-page-panel-id="fastq"]').waitFor();
    await redraw();
  };
  await replaceBundle();
  await confirmation.waitFor({ state: "detached" });
  assert.equal(setupRan, false, "A new bundle does not inherit the previous bundle's pending download consent");

  const releaseSave = Promise.withResolvers();
  await page.route("**/api/state/save", async (route) => {
    await releaseSave.promise;
    await route.fulfill({ json: {} });
  }, { times: 1 });
  await Promise.all([page.waitForRequest("**/api/state/save"), startSetup.click()]);
  await replaceBundle();
  const readsBeforeSave = networkReads;
  await Promise.all([page.waitForResponse("**/api/state/save"), releaseSave.resolve()]);
  await redraw();
  assert.equal(networkReads, readsBeforeSave, "A delayed click's save must not start Setup on the replacement bundle");

  await startSetup.click();
  await confirmation.waitFor();
  allowUpdateChecks = false;
  await Promise.all([
    page.waitForResponse("**/api/setup/stream"),
    confirmation.getByRole("button", { name: "Run Setup" }).click(),
  ]);
  assert.equal(setupRan, true);
  assert.equal(await page.evaluate(() => window.updateChecks), 2, "Setup checks the current update preference after confirmation");
  await startSetup.waitFor({ state: "detached" });

  // #1719: actions with the same manifest ID on different rows still target
  // the correct row, including a click before the next animation frame.
  const actionRequests = [];
  await page.route("**/api/run/stream", (route) => {
    actionRequests.push(route.request().postDataJSON());
    return route.fulfill({
      contentType: "application/x-ndjson",
      body: '{"type":"complete","result":{"exitCode":0,"command":"fixture"}}\n',
    });
  });
  await page.evaluate(async () => {
    const { state } = await import("/client/state.js");
    delete state.manifest.prerequisites;
    delete state.manifest.resultDocument;
    state.activePageID = "action-fixture";
    state.manifest.pages.push({
      id: state.activePageID, title: "Action fixture",
      sections: [{ id: "fixture", controls: [{
        id: "fixture-rows", kind: "libraryList", label: "Fixture rows",
        columns: [{ id: "name", title: "Name" }],
        rows: [
          { id: "z", title: "Zulu", values: { path: '/two "x".bam' } },
          { id: "a", title: "Alpha", values: { path: "/one.bam" } },
          { id: "disabled", title: "Disabled" },
        ],
        rowActions: [
          { id: "run", title: "Run", command: { executable: "fixture", arguments: ["{{row.path}}"] } },
          {
            id: "delete", title: "Delete file", iconOnly: true, role: "destructive",
            command: { executable: "fixture", arguments: ["{{row.path}}"] },
            confirm: { title: "Delete the file?", requiredText: "DELETE", confirmButtonTitle: "Delete" },
          },
        ],
      }] }],
    });
  });
  await redraw();
  // File-state responses change the action's context. Finish those redraws
  // before testing focus restoration across a sort with unchanged context.
  const settleFileStates = async () => {
    const pending = await page.evaluateHandle(async () => (await import("/client/state.js")).state.loadingFileStates);
    await page.waitForFunction((requests) => requests.size === 0, pending, { timeout: 30_000 });
    await pending.dispose();
  };
  await settleFileStates();
  await redraw();
  await Promise.all([
    page.waitForResponse("**/api/run/stream"),
    page.evaluate(() => new Promise((resolve) => {
      window.addEventListener("wgsextract-gui-rendered", () => {
        const focused = document.activeElement;
        resolve(focused?.closest("tr")?.cells[0]?.textContent.trim());
        document.querySelector("tr[data-filter-text^='disabled'] .action-icon").dispatchEvent(new MouseEvent("click", { bubbles: true }));
        focused?.querySelector(".action-icon")?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      }, { once: true });
      // Focus and sort in one browser task so a pending redraw cannot separate them.
      document.querySelector('tr[data-filter-text^="zulu"] button[data-action-id="run"]').focus();
      document.querySelector('[data-library-sort="control:fixture-rows"]').click();
    })).then((row) => assert.equal(row, "Zulu", "Sorting must preserve focus on the original row")),
  ]);
  await redraw();
  assert.deepEqual(actionRequests.map(({ action, context }) => [action.controlID, context.rowValues.path]), [
    ["fixture-rows", '/two "x".bam'],
  ]);
  const filter = page.getByRole("searchbox");
  await filter.fill("alpha");
  await page.getByRole("row", { name: /Alpha/ }).waitFor();
  assert.equal(await page.getByRole("row", { name: /Zulu/ }).count(), 0);

  await filter.clear();
  await redraw();

  // #1791: restore the correct icon action after file metadata and row order change.
  const zulu = page.getByRole("row", { name: /Zulu/ });
  const deleteZulu = zulu.getByRole("button", { name: "Delete file", exact: true });
  const deleteDialog = page.getByRole("dialog", { name: "Delete the file?" });
  const confirmationInput = deleteDialog.getByRole("textbox");
  const cancelDelete = deleteDialog.getByRole("button", { name: "Cancel" });
  const confirmDelete = deleteDialog.getByRole("button", { name: "Delete", exact: true });
  const releaseFileStates = Promise.withResolvers();
  const fileStateRoute = async (route) => {
    await releaseFileStates.promise;
    await route.fulfill({ json: { values: {} } });
  };
  await page.route("**/api/file-state", fileStateRoute);
  try {
    await page.evaluate(async () => (await import("/client/operations-data.js")).clearFileStateCache());
    await redraw();
    // A pointer click need not focus buttons (e.g. on WebKit).
    await deleteZulu.dispatchEvent("click");
    await expectFocus(confirmationInput);
  } finally {
    releaseFileStates.resolve();
  }
  await settleFileStates();
  await page.unroute("**/api/file-state", fileStateRoute);
  await redraw();
  await page.keyboard.press("Shift+Tab");
  await expectFocus(cancelDelete);
  await confirmationInput.click();
  await expectFocus(confirmationInput);
  await page.keyboard.press("Shift+Tab");
  await expectFocus(cancelDelete);
  await page.keyboard.press("Tab");
  await expectFocus(confirmationInput);
  await page.keyboard.type("DELETE");
  await page.waitForFunction(() => !document.querySelector("[data-confirm-run]")?.disabled);
  await page.keyboard.press("Shift+Tab");
  await expectFocus(confirmDelete);
  await page.evaluate(async () => {
    const { state } = await import("/client/state.js");
    state.librarySorts.set("control:fixture-rows", { column: "name", descending: true });
  });
  await redraw();
  await expectFocus(confirmDelete);
  await page.screenshot({ path: path.join(output, "action-confirmation-focus.png") });
  await page.keyboard.press("Escape");
  await deleteDialog.waitFor({ state: "detached" });
  await expectFocus(deleteZulu);
  assert.equal(actionRequests.length, 1, "Escaping confirmation must not run the delete action");

  // A result card's opener must survive a redraw that reuses its key for another row.
  await page.route("**/api/existing-output", (route) => route.fulfill({ json: { kind: "display", cardPath: "/card.html" } }));
  await page.route("**/api/result/card", (route) => route.fulfill({
    json: { path: "/card.html", name: "Fixture", html: "<p>Existing result</p>" },
  }));
  await page.evaluate(async () => {
    const { state } = await import("/client/state.js");
    state.manifest.resultDocument = { schema: "wgsextract.result/1" };
  });
  const opener = zulu.getByRole("button", { name: "Run" });
  await opener.click();
  const card = page.getByRole("dialog", { name: "Result card" });
  await card.waitFor();
  await page.evaluate(async () => {
    const { state } = await import("/client/state.js");
    state.librarySorts.set("control:fixture-rows", { column: "name", descending: false });
  });
  await redraw();
  await card.getByRole("button", { name: "Close" }).press("Escape");
  assert.equal(await opener.evaluate((button) => document.activeElement === button), true);

  await page.evaluate(async () => {
    const { state } = await import("/client/state.js");
    state.activePageID = "dna-test-files";
    state.fieldValues.microarray_input_source = "vcf_path";
    state.fieldValues.vcf_path = "/primary.vcf.gz\n/secondary.vcf.gz";
  });
  await redraw();
  await page.route("**/api/viewer/open", (route) => route.fulfill({ json: { problem: "libraryUnavailable" } }));
  const [opening] = await Promise.all([
    page.waitForRequest("**/api/viewer/open"),
    page.locator("[data-view-reads=vcf_path]").click(),
  ]);
  assert.equal(opening.postDataJSON().path, "/primary.vcf.gz");
  await page.locator(".genome-viewer-close").click();

  const french = parseTomlStrings(await readFile(new URL("../../resources/BuiltinStrings/strings.fr.toml", import.meta.url), "utf8"));
  await page.locator('[data-page-id="settings"]').click();
  await page.locator('[data-section-toggle="settings/standard-ui-options"]').click();
  await page.locator("[data-locale-picker]").selectOption("fr");
  await page.waitForFunction(() => document.documentElement.lang === "fr");
  await page.waitForFunction((label) => window.nativeStrings?.["app.desktop.menu.loadBundle"] === label,
    french["app.desktop.menu.loadBundle"]);
  await page.getByRole("separator", { name: french["app.desktop.resizeSidebar"] }).waitFor();
  await updateToggle.click();
  const localizedUpdate = page.getByRole("dialog", { name: french["app.update.availableTitle"] });
  await localizedUpdate.getByRole("button", { name: french["app.update.download"] }).waitFor();
  await localizedUpdate.getByText(french["app.update.availableMessage"].replace("%{version}", "1.1")).waitFor();
  await page.screenshot({ path: path.join(output, "update-fr.png") });
  await localizedUpdate.press("Escape");
  await page.evaluate(() => window.dispatchEvent(new Event("wgsextract-gui-show-about")));
  const about = page.getByRole("dialog", { name: french["app.desktop.menu.about"].replace("%{name}", "WGS Extract GUI") });
  await about.waitFor();
  await page.screenshot({ path: path.join(output, "about-fr.png") });
  await about.getByRole("button", { name: "OK", exact: true }).click();

  await Promise.all([
    page.waitForEvent("console", { predicate: (message) => message.type() === "error" && message.text().includes("Unhandled desktop UI rejection:") }),
    page.waitForEvent("console", { predicate: (message) => message.type() === "error" && message.text().includes("Unhandled desktop UI error:") }),
    page.evaluate(() => {
      void Promise.reject(new Error("Async handler fixture"));
      setTimeout(() => { throw new Error("Sync handler fixture"); }, 0);
    }),
  ]);
  assert.deepEqual(externalRequests, []);
} finally {
  await browser.close();
  if (server.exitCode === null) server.kill();
  await serverStopped;
}
