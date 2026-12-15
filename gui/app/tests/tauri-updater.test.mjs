import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { localizationLabels, mergeTables, parseTomlStrings } from "../dist/shared/localization.js";

globalThis.localStorage = {
  getItem() {
    return null;
  },
  setItem() {},
};
globalThis.window = Object.assign(new EventTarget(), {
  innerHeight: 900,
  setTimeout,
  clearTimeout,
});

const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { applyMenuCheckResult, checkForUpdates, dismissUpdatePopover, downloadUpdate, initializeTauriUpdater, installUpdate, updateInProgressOrCached } = await import("../dist/web/src/client/tauri-updater.js");
const { renderUpdatePopover } = await import("../dist/web/src/client/view/update.js");
function jsonResponse(body, status = 200) {
  const payload = JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: "",
    headers: { get: (name) => (name.toLowerCase() === "content-type" ? "application/json" : null) },
    async text() { return payload; },
    async json() { return JSON.parse(payload); },
  };
}

globalThis.fetch = async () => jsonResponse(state.networkSettings);
const [englishRaw, frenchRaw] = await Promise.all([
  readFile(new URL("../../resources/BuiltinStrings/strings.en.toml", import.meta.url), "utf8"),
  readFile(new URL("../../resources/BuiltinStrings/strings.fr.toml", import.meta.url), "utf8"),
]);
const english = parseTomlStrings(englishRaw);
const french = parseTomlStrings(frenchRaw);
const englishLabels = localizationLabels(english);

function resetState() {
  Object.assign(state, createInitialState(), {
    applicationVersion: "1.0.0",
    labels: englishLabels,
    networkSettings: { consent: "accepted", allowUpdateChecks: true, mode: "automatic", detectedCost: "unconstrained" },
  });
  delete globalThis.window.__TAURI__;
}

function setTauriMock(invoke) {
  globalThis.window.__TAURI__ = {
    core: { invoke },
    event: { listen: async () => () => {} },
  };
}

test("#1715 a check error without an update resource offers to retry the check", async () => {
  resetState();
  setTauriMock(async () => { throw new Error("Offline"); });
  await checkForUpdates({ revealOnAvailable: true });
  const popover = renderUpdatePopover();
  assert.match(popover, /data-update-retry-check[^>]*>Retry check</);
  assert.doesNotMatch(popover, /data-update-download/);
});

test("#1715 a failed recheck offers Retry check even with a retained update resource", async () => {
  resetState();
  setTauriMock(async () => ({ currentVersion: "1.0", availableVersion: "1.1", updateRid: 7 }));
  await checkForUpdates();
  setTauriMock(async () => { throw new Error("Offline"); });
  await checkForUpdates({ revealOnAvailable: true });

  assert.equal(state.update.updateRid, 7);
  assert.match(renderUpdatePopover(), /data-update-retry-check[^>]*>Retry check</);
});

test("#1715 repeated clicks invoke the installer only once", async () => {
  resetState();
  Object.assign(state.update, { status: "downloaded", updateRid: 7, bytesRid: 8 });
  const installed = Promise.withResolvers();
  const calls = [];
  setTauriMock((command) => {
    calls.push(command);
    return installed.promise;
  });
  const first = installUpdate();
  const second = installUpdate();
  assert.deepEqual(calls, ["gfc_update_install"]);
  installed.resolve();
  await Promise.all([first, second]);
});

test("dedupes concurrent updater checks", async () => {
  resetState();
  let resolveCheck;
  let callCount = 0;
  setTauriMock((command, args) => {
    callCount += 1;
    assert.equal(command, "gfc_update_check");
    assert.deepEqual(args, { priorUpdateRid: null, priorBytesRid: null });
    return new Promise((resolve) => {
      resolveCheck = resolve;
    });
  });

  const first = checkForUpdates({ revealOnAvailable: true });
  const second = checkForUpdates({ revealOnAvailable: false });

  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(callCount, 1);
  assert.equal(typeof first?.then, "function");
  assert.equal(typeof second?.then, "function");

  resolveCheck({
    currentVersion: "1.0.0",
    availableVersion: "1.1.0",
    updateRid: 7,
    body: "Release notes",
  });
  await Promise.all([first, second]);

  assert.equal(state.update.status, "available");
  assert.equal(state.update.updateRid, 7);
  assert.equal(state.update.availableVersion, "1.1.0");
  assert.equal(state.update.popoverVisible, true);
});

test("passes prior updater resources to a replacement check", async () => {
  resetState();
  setTauriMock((command, args) => {
    assert.equal(command, "gfc_update_check");
    assert.deepEqual(args, { priorUpdateRid: 7, priorBytesRid: 9 });
    return Promise.resolve({
      currentVersion: "1.0.0",
      availableVersion: "1.1.0",
      updateRid: 11,
      body: "Release notes",
    });
  });
  state.update.updateRid = 7;
  state.update.bytesRid = 9;
  state.update.status = "downloaded";

  await checkForUpdates();

  assert.equal(state.update.status, "available");
  assert.equal(state.update.updateRid, 11);
  assert.equal(state.update.bytesRid, null);
});

test("skips re-download when update bytes are already cached", async () => {
  resetState();
  let invoked = false;
  setTauriMock(() => {
    invoked = true;
    throw new Error("download should not be invoked");
  });
  state.update.updateRid = 7;
  state.update.bytesRid = 9;
  state.update.status = "error";

  await downloadUpdate();

  assert.equal(invoked, false);
  assert.equal(state.update.status, "error");
  assert.equal(state.update.bytesRid, 9);
});

test("#1591 an update found on Wi-Fi waits for confirmation after the connection becomes metered", async (t) => {
  resetState();
  state.update.updateRid = 7;
  state.update.status = "available";
  t.mock.method(globalThis, "fetch", async () => jsonResponse({ ...state.networkSettings, detectedCost: "constrained" }));
  const downloads = [];
  setTauriMock(async (command) => {
    downloads.push(command);
    return { bytesRid: 8, downloadedBytes: 10 };
  });

  await downloadUpdate("auto");
  assert.deepEqual(downloads, []);
  assert.equal(state.update.status, "available");
  await downloadUpdate();
  assert.deepEqual(downloads, ["gfc_update_download"]);
  assert.equal(state.update.status, "downloaded");
});

test("#1591 automatic download uses the new unrestricted connection after cached Low", async (t) => {
  resetState();
  state.networkSettings.detectedCost = "constrained";
  state.update.updateRid = 7;
  state.update.status = "available";
  t.mock.method(globalThis, "fetch", async () => jsonResponse({ ...state.networkSettings, detectedCost: "unconstrained" }));
  setTauriMock(async () => ({ bytesRid: 8, downloadedBytes: 10 }));

  await downloadUpdate("auto");

  assert.equal(state.update.status, "downloaded");
});

test("does not invoke install without both updater resources", async () => {
  resetState();
  let invoked = false;
  setTauriMock(() => {
    invoked = true;
    return Promise.resolve();
  });
  state.update.updateRid = 7;
  state.update.bytesRid = null;

  await installUpdate();

  assert.equal(invoked, false);
  assert.equal(state.update.status, "idle");
});

test("#1052 Network mode Off keeps startup offline while subscribing to local updater progress", async () => {
  resetState();
  // The desktop shell asks for the startup check; Network mode Off overrides it.
  state.autoUpdate = true;
  state.networkSettings.mode = "off";
  let progressHandler;
  const originalSetTimeout = globalThis.window.setTimeout;
  const pending = [];
  const commands = [];
  globalThis.window.setTimeout = (callback) => { pending.push(callback); return 0; };
  globalThis.window.__TAURI__ = {
    core: {
      invoke: async (command) => { commands.push(command); return {}; },
    },
    event: {
      listen: async (event, handler) => {
        assert.ok(["gfc-update-progress", "gfc-update-menu-check"].includes(event), event);
        if (event === "gfc-update-progress") progressHandler = handler;
        return () => {};
      },
    },
  };

  try {
    initializeTauriUpdater();
    await new Promise((resolve) => setImmediate(resolve));

    assert.equal(state.update.supported, true);
    assert.equal(typeof progressHandler, "function");
    for (const callback of pending.splice(0)) callback();
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(commands, []);
    assert.equal(state.update.checked, false);

    progressHandler({
      payload: {
        event: "progress",
        version: "1.1.0",
        downloadedBytes: 512,
        contentLength: 1024,
        percent: 50,
      },
    });

    assert.equal(state.update.availableVersion, "1.1.0");
    assert.equal(state.update.downloadedBytes, 512);
    assert.equal(state.update.contentLength, 1024);
    assert.equal(state.update.percent, 50);

    progressHandler({
      payload: {
        event: "finished",
        version: "1.1.0",
        downloadedBytes: 0,
        contentLength: null,
        percent: null,
      },
    });

    assert.equal(state.update.percent, 100);
  } finally {
    globalThis.window.setTimeout = originalSetTimeout;
  }
});

/** Each startup test needs its own module instance: initializeTauriUpdater runs once per page. */
async function freshUpdater(tag) {
  return import(`../dist/web/src/client/tauri-updater.js?${tag}`);
}

for (const contentLength of [null, 1024]) {
  const total = contentLength === null ? "unknown" : "known";
  test(`#1793 update progress reports an accessible value only when measurable (${total} total)`, async () => {
    resetState();
    let progressHandler;
    let duringDownload;
    setTauriMock(async (command) => {
      if (command === "gfc_update_check") return { currentVersion: "1.0", availableVersion: "1.1", updateRid: 7 };
      progressHandler({ payload: {
        event: "progress", version: "1.1", downloadedBytes: 512, contentLength,
        percent: contentLength === null ? null : 50,
      } });
      duringDownload = renderUpdatePopover();
      return { bytesRid: 8 };
    });
    window.__TAURI__.event.listen = async (event, handler) => {
      if (event === "gfc-update-progress") progressHandler = handler;
      return () => {};
    };
    const updater = await freshUpdater(`download-progress-${total}`);
    updater.initializeTauriUpdater(false);
    await new Promise((resolve) => setImmediate(resolve));
    await updater.checkForUpdates();
    await updater.downloadUpdate();

    assert.match(duringDownload, /role="progressbar"/);
    if (contentLength === null) {
      assert.doesNotMatch(duringDownload, /aria-valuenow=/);
      assert.doesNotMatch(duringDownload, />0%</);
    } else {
      assert.match(duringDownload, /aria-valuenow="50"/);
    }
    assert.match(renderUpdatePopover(), /aria-valuenow="100"/);
  });
}

test("#1715 browser mode does not start polling for the updater bridge", async (t) => {
  resetState();
  const timeout = t.mock.method(window, "setTimeout", () => 0);
  const updater = await freshUpdater("plain-browser");
  updater.initializeTauriUpdater();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(timeout.mock.callCount(), 0);
});

async function runStartup(tag, invoke) {
  const originalSetTimeout = globalThis.window.setTimeout;
  const pending = [];
  globalThis.window.setTimeout = (callback) => { pending.push(callback); return 0; };
  setTauriMock(invoke);
  try {
    const updater = await freshUpdater(tag);
    updater.initializeTauriUpdater();
    await new Promise((resolve) => setImmediate(resolve));
    for (const callback of pending.splice(0)) {
      callback();
    }
    for (let turn = 0; turn < 5; turn++) {
      await new Promise((resolve) => setImmediate(resolve));
    }
    return pending;
  } finally {
    globalThis.window.setTimeout = originalSetTimeout;
  }
}

test("#1591 an installed app checks at startup when its launch setting is on", async () => {
  resetState();
  state.autoUpdate = true;
  const commands = [];
  await runStartup("startup-check", async (command) => {
    commands.push(command);
    return { currentVersion: "0.8.9", availableVersion: "0.8.10", updateRid: 3, body: "" };
  });

  assert.deepEqual(commands, ["gfc_update_check"]);
  assert.equal(state.update.status, "available");
  assert.equal(state.update.availableVersion, "0.8.10");
  assert.equal(state.update.popoverVisible, true);
});

test("#1591 a scheduled update check honors Off saved in another window", async (t) => {
  resetState();
  state.autoUpdate = true;
  t.mock.method(globalThis, "fetch", async () => jsonResponse({ ...state.networkSettings, mode: "off" }));
  const commands = [];
  await runStartup("startup-off-elsewhere", async (command) => { commands.push(command); });
  assert.deepEqual(commands, []);
  assert.equal(state.update.checked, false);
});

test("a failed startup update check leaves no error button behind", async () => {
  resetState();
  state.autoUpdate = true;
  await runStartup("startup-offline", async () => {
    throw new Error("error sending request for url");
  });

  assert.equal(state.update.status, "idle");
  assert.equal(state.update.popoverVisible, false);
});

test("a check the user asked for still reports its failure", async () => {
  resetState();
  setTauriMock(async () => {
    throw new Error("error sending request for url");
  });
  await checkForUpdates({ revealOnAvailable: true });

  assert.equal(state.update.status, "error");
  assert.ok(renderUpdatePopover().includes(english["app.update.checkError"].replace("%{error}", "error sending request for url")));
});

test("#1793 an open updater uses the active catalog, including recovery actions and version arguments", async () => {
  resetState();
  setTauriMock(async (command) => {
    if (command === "gfc_update_check") return { currentVersion: "1.0", availableVersion: "1.2", updateRid: 7 };
    if (command === "gfc_update_download") return { bytesRid: 8 };
    throw "permission denied";
  });
  await checkForUpdates({ revealOnAvailable: true });
  assert.ok(renderUpdatePopover().includes(english["app.update.download"]));

  state.labels = localizationLabels(mergeTables(english, french));
  assert.ok(renderUpdatePopover().includes(french["app.update.availableMessage"].replace("%{version}", "1.2")));
  assert.ok(renderUpdatePopover().includes(french["app.update.download"]));
  await downloadUpdate();
  assert.ok(renderUpdatePopover().includes(french["app.update.downloadedMessage"]));
  assert.ok(renderUpdatePopover().includes(french["app.update.progress"]));
  await installUpdate();
  assert.ok(renderUpdatePopover().includes(french["app.update.installError"].replace("%{error}", "permission denied")));
  assert.ok(renderUpdatePopover().includes(french["app.update.retryInstall"]));
  assert.doesNotMatch(renderUpdatePopover(), /data-update-download/);
});

test("#1793 updater availability uses the native code, not English error text", async () => {
  resetState();
  setTauriMock(async () => { throw { code: "not-configured", detail: "Updater unavailable" }; });
  await checkForUpdates({ revealOnAvailable: true });
  assert.equal(renderUpdatePopover(), "");
  assert.equal(state.update.supported, false);
});

test("unchecking Allow check for updates stops the startup check but not File > Check for Updates", async () => {
  resetState();
  state.autoUpdate = true;
  state.networkSettings.allowUpdateChecks = false;
  const originalSetTimeout = globalThis.window.setTimeout;
  const pending = [];
  globalThis.window.setTimeout = (callback) => { pending.push(callback); return 0; };
  const commands = [];
  setTauriMock(async (command) => { commands.push(command); return {}; });
  try {
    const updater = await freshUpdater("startup-update-checks-off");
    updater.initializeTauriUpdater();
    await new Promise((resolve) => setImmediate(resolve));
    for (const callback of pending.splice(0)) callback();
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(commands, []);
    await updater.checkForUpdates();
    assert.deepEqual(commands, ["gfc_update_check"]);
  } finally {
    globalThis.window.setTimeout = originalSetTimeout;
  }
});

test("switching Network mode to Off before the delayed startup check fires cancels it", async () => {
  resetState();
  state.autoUpdate = true;
  const originalSetTimeout = globalThis.window.setTimeout;
  const pending = [];
  globalThis.window.setTimeout = (callback) => { pending.push(callback); return 0; };
  let invoked = false;
  setTauriMock(async () => { invoked = true; return {}; });
  try {
    const updater = await freshUpdater("startup-privacy-later");
    updater.initializeTauriUpdater();
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(pending.length, 1);
    state.networkSettings.mode = "off";
    pending[0]();
    await new Promise((resolve) => setImmediate(resolve));
  } finally {
    globalThis.window.setTimeout = originalSetTimeout;
  }
  assert.equal(invoked, false);
});

test("an update being downloaded, installed or kept for a retry counts as in progress, so Rerun Setup leaves it alone", () => {
  // Review of #1701: a fresh check closed the cached update bytes and forced another download.
  resetState();
  assert.equal(updateInProgressOrCached(), false);
  for (const status of ["downloading", "downloaded", "installing"]) {
    state.update.status = status;
    assert.equal(updateInProgressOrCached(), true, status);
  }
  state.update.status = "error";
  state.update.bytesRid = 7;
  assert.equal(updateInProgressOrCached(), true, "a failed install keeps its bytes for a retry");
});

test("File > Check for Updates reports what it found, so the version warning follows it", async () => {
  // Review of #1701: with automatic checks off, a release found from the menu and declined left the version uncolored.
  const { isAppVersionOutOfDate } = await import("../dist/web/src/client/view/app-version.js");
  resetState();
  applyMenuCheckResult({ currentVersion: "1.0.0", availableVersion: "1.1.0" });
  assert.equal(state.update.availableVersion, "1.1.0");
  assert.equal(isAppVersionOutOfDate(), true);
  applyMenuCheckResult({ currentVersion: "1.0.0", availableVersion: "" });
  assert.equal(state.update.availableVersion, "");
  assert.equal(state.update.status, "none");
  assert.equal(isAppVersionOutOfDate(), false);

  state.update.status = "downloaded";
  state.update.availableVersion = "1.1.0";
  applyMenuCheckResult({ currentVersion: "1.0.0", availableVersion: "" });
  assert.equal(state.update.availableVersion, "1.1.0", "an update this window is handling keeps its state");
});

test("an update offered before setup has finished can wait: Not Now closes it and setup carries on", async () => {
  // A first launch of an older release offered the newer one with only Download.
  resetState();
  setTauriMock(async (command) => {
    if (command === "gfc_update_check") return { currentVersion: "1.0", availableVersion: "1.2", updateRid: 7 };
    if (command === "gfc_update_download") return { bytesRid: 8 };
    throw new Error(`unexpected ${command}`);
  });
  await checkForUpdates({ revealOnAvailable: true });
  assert.equal(state.update.popoverVisible, true);
  assert.match(renderUpdatePopover(), new RegExp(`data-update-later>${english["app.update.notNow"]}<`));
  assert.match(renderUpdatePopover(), /data-update-download/);

  dismissUpdatePopover();
  assert.equal(state.update.popoverVisible, false);
  assert.equal(state.update.status, "available", "the update stays in the sidebar for later");

  await downloadUpdate();
  state.update.popoverVisible = true;
  assert.match(renderUpdatePopover(), /data-update-later/, "a downloaded update can wait too");
  state.update.status = "installing";
  assert.doesNotMatch(renderUpdatePopover(), /data-update-later/, "an installing update cannot");
});

test("installing an update stops a running Setup first and waits for it", async () => {
  // A Setup the old app left running held the CLI runtime's lock, so the updated app's Setup failed.
  const { registerSetupStopper } = await import("../dist/web/src/client/setup-stop.js");
  resetState();
  const events = [];
  registerSetupStopper(async () => {
    events.push("stop setup");
    await new Promise((resolve) => setImmediate(resolve));
    events.push("setup stopped");
  });
  setTauriMock(async (command) => {
    events.push(command);
    if (command === "gfc_update_check") return { currentVersion: "1.0", availableVersion: "1.2", updateRid: 7 };
    if (command === "gfc_update_download") return { bytesRid: 8 };
  });
  await checkForUpdates();
  await downloadUpdate();
  await installUpdate();
  registerSetupStopper(() => undefined);

  assert.deepEqual(events, ["gfc_update_check", "gfc_update_download", "stop setup", "setup stopped", "gfc_update_install"]);
});

test("an app installed for every user tells a standard user to ask an administrator, and never downloads", async () => {
  resetState();
  const commands = [];
  setTauriMock(async (command) => {
    commands.push(command);
    if (command === "gfc_update_check") {
      return { currentVersion: "1.0", availableVersion: "1.2", updateRid: 7, updateRights: "needsAdministrator" };
    }
    return { bytesRid: 8 };
  });
  await checkForUpdates({ revealOnAvailable: true, autoDownloadAndInstall: true });
  const popover = renderUpdatePopover();
  assert.ok(popover.includes(english["app.update.needsAdministrator"].replace("%{version}", "1.2")));
  assert.doesNotMatch(popover, /data-update-download/);
  assert.deepEqual(commands, ["gfc_update_check"]);
});

test("an administrator is told Windows will ask them to allow the update", async () => {
  resetState();
  setTauriMock(async (command) => command === "gfc_update_check"
    ? { currentVersion: "1.0", availableVersion: "1.2", updateRid: 7, updateRights: "needsElevation" }
    : { bytesRid: 8 });
  await checkForUpdates({ revealOnAvailable: true });
  const popover = renderUpdatePopover();
  assert.ok(popover.includes(english["app.update.needsElevation"]));
  assert.match(popover, /data-update-download/);
  await downloadUpdate();
  assert.ok(renderUpdatePopover().includes(english["app.update.needsElevation"]));
});

test("an app the user installed for themselves says nothing about administrators", async () => {
  resetState();
  setTauriMock(async () => ({ currentVersion: "1.0", availableVersion: "1.2", updateRid: 7 }));
  await checkForUpdates({ revealOnAvailable: true });
  assert.equal(state.update.rights, "allowed");
  assert.ok(!renderUpdatePopover().includes(english["app.update.needsElevation"]));
});
