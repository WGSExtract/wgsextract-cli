import assert from "node:assert/strict";
import { getEventListeners } from "node:events";
import test from "node:test";
import { exploreSchedules } from "./support/schedule.mjs";

class FakeElement extends EventTarget {
  constructor(tagName = "div") {
    super();
    this.tagName = tagName.toUpperCase();
    this.className = "";
    this.id = "";
    this.style = {};
    this.dataset = {};
    this.attributes = new Map();
    this.children = [];
    this.parentNode = null;
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.inert = false;
    this.value = "";
    this.type = "";
    this.title = "";
    this.srcdoc = "";
    this.textContent = "";
    this.innerHTML = "";
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.open = false;
    this.returnValue = "";
    this.classList = {
      tokens: new Set(),
      toggle(name, force) {
        if (force === undefined) {
          if (this.tokens.has(name)) this.tokens.delete(name);
          else this.tokens.add(name);
        } else if (force) {
          this.tokens.add(name);
        } else {
          this.tokens.delete(name);
        }
      },
    };
  }

  get isConnected() {
    let node = this;
    while (node.parentNode) node = node.parentNode;
    return node === fakeDocument.body;
  }

  contains(target) {
    let node = target;
    while (node) {
      if (node === this) return true;
      node = node.parentNode;
    }
    return false;
  }

  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }

  getAttribute(name) {
    return this.attributes.get(name) ?? null;
  }

  removeAttribute(name) {
    this.attributes.delete(name);
  }

  append(...nodes) {
    for (const node of nodes) {
      if (node instanceof FakeElement) {
        node.parentNode = this;
        this.children.push(node);
      } else if (node != null) {
        this.textContent += String(node);
      }
    }
  }

  replaceChildren(...nodes) {
    for (const child of this.children) child.parentNode = null;
    this.children = [];
    this.textContent = "";
    this.append(...nodes);
  }

  remove() {
    if (!this.parentNode) return;
    const index = this.parentNode.children.indexOf(this);
    if (index >= 0) this.parentNode.children.splice(index, 1);
    this.parentNode = null;
  }

  focus() {
    fakeDocument.activeElement = this;
  }

  showModal() {
    this.open = true;
  }

  close(returnValue) {
    if (returnValue !== undefined) this.returnValue = returnValue;
    this.open = false;
    this.dispatchEvent(new Event("close"));
  }

  matches(selector) {
    return selector.split(",").map((part) => part.trim()).some((part) => {
      if (part === "button") return this.tagName === "BUTTON";
      if (part === "#app") return this.id === "app";
      if (part === "[data-network-setting]") return this.dataset.networkSetting !== undefined;
      if (part.startsWith("[") && part.endsWith("]")) {
        const inner = part.slice(1, -1);
        const [attr, raw] = inner.split("=");
        if (attr.startsWith("data-")) {
          const camel = attr.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
          if (raw === undefined) return this.dataset[camel] !== undefined;
          return this.dataset[camel] === raw.replace(/^["']|["']$/g, "");
        }
        return raw === undefined ? this.attributes.has(attr) : this.attributes.get(attr) === raw.replace(/^["']|["']$/g, "");
      }
      return false;
    });
  }

  closest(selector) {
    let node = this;
    while (node) {
      if (node.matches(selector)) return node;
      node = node.parentNode;
    }
    return null;
  }

  querySelectorAll(selector) {
    const found = [];
    const visit = (node) => {
      for (const child of node.children) {
        if (child.matches(selector)) found.push(child);
        visit(child);
      }
    };
    visit(this);
    return found;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] ?? null;
  }
}

class FakeInputElement extends FakeElement {
  constructor() {
    super("input");
  }
}

class FakeSelectElement extends FakeElement {
  constructor() {
    super("select");
  }
}

class FakeFormElement extends FakeElement {
  constructor() {
    super("form");
    this.elementsMap = new Map();
    this.elements = {
      namedItem: (name) => this.elementsMap.get(name) ?? null,
    };
  }
}

const fakeBody = new FakeElement("body");
const fakeApp = new FakeElement("div");
fakeApp.id = "app";
fakeBody.append(fakeApp);

const normalizeListenerOptions = (options) => (typeof options === "boolean" ? { capture: options } : options);

const fakeDocument = Object.assign(new EventTarget(), {
  body: fakeBody,
  activeElement: null,
  addEventListener(type, listener, options) {
    EventTarget.prototype.addEventListener.call(this, type, listener, normalizeListenerOptions(options));
  },
  removeEventListener(type, listener, options) {
    EventTarget.prototype.removeEventListener.call(this, type, listener, normalizeListenerOptions(options));
  },
  createElement(tag) {
    if (tag === "input") return new FakeInputElement();
    if (tag === "select") return new FakeSelectElement();
    if (tag === "form") return new FakeFormElement();
    return new FakeElement(tag);
  },
  querySelector(selector) {
    if (selector === "#app") return fakeApp;
    return fakeBody.querySelector(selector);
  },
  querySelectorAll(selector) {
    return fakeBody.querySelectorAll(selector);
  },
});

const queuedFrames = [];
globalThis.requestAnimationFrame = (callback) => {
  queuedFrames.push(callback);
  return queuedFrames.length;
};

function drainAnimationFrames() {
  while (queuedFrames.length > 0) {
    const batch = queuedFrames.splice(0);
    for (const callback of batch) callback();
  }
}

const fakeWindow = Object.assign(new EventTarget(), {
  innerHeight: 900,
  setTimeout,
  clearTimeout,
  requestAnimationFrame: globalThis.requestAnimationFrame,
});

globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.window = fakeWindow;
globalThis.document = fakeDocument;
globalThis.Element = FakeElement;
globalThis.HTMLElement = FakeElement;
globalThis.HTMLInputElement = FakeInputElement;
globalThis.HTMLSelectElement = FakeSelectElement;
globalThis.HTMLButtonElement = FakeElement;
globalThis.HTMLFormElement = FakeFormElement;
globalThis.CSS = { escape: (value) => String(value) };

const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { setRender } = await import("../dist/web/src/client/rerender.js");
const {
  beginBundleSwitch,
  completeBundleInstall,
} = await import("../dist/web/src/client/operations-state.js");
const {
  clearActionPrecheckCache,
  clearDataSourceCache,
  clearStorageSummaryCache,
  ensureActionPrecheck,
  ensureDataSource,
  ensureStorageSummary,
} = await import("../dist/web/src/client/operations-data.js");
const { clearSetupPreflight, ensureSetupPreflight, resolveSetupPreflight } =
  await import("../dist/web/src/client/operations-setup-preflight.js");
const { runSetup } = await import("../dist/web/src/client/operations-setup.js");
const { loadBundleFromPicker } = await import("../dist/web/src/client/bundle-loading.js");
const { bindNetworkSettings, syncNetworkSettingsControls } =
  await import("../dist/web/src/client/network-consent.js");
const { missingPrerequisites } = await import("../dist/web/src/client/operations-prerequisites.js");
const { closeResultCard, openHistoryResultCard, openResultCard } =
  await import("../dist/web/src/client/result-card-dialog.js");
const { applyMenuCheckResult, checkForUpdates, downloadUpdate, installUpdate } =
  await import("../dist/web/src/client/tauri-updater.js");
const { registerSetupStopper } = await import("../dist/web/src/client/setup-stop.js");
const { createGenePrerequisitesController } =
  await import("../dist/web/src/client/gene-page-prerequisites.js");
const { openBrowserPathPicker } = await import("../dist/web/src/client/browser-path-picker.js");
const { reserveStream } = await import("../dist/web/src/client/stream-slots.js");
const { streamCommand } = await import("../dist/web/src/client/operations-actions.js");
const { requestStopJob, runningJobControls } = await import("../dist/web/src/client/job-controls.js");
const { confirmPending } = await import("../dist/web/src/client/view/confirmation.js");
const { setFieldValues } = await import("../dist/web/src/client/field-selection.js");

setRender(() => {});

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function abortableHold(hold, label, signal) {
  if (signal?.aborted) {
    return Promise.reject(new DOMException("Aborted", "AbortError"));
  }
  return new Promise((resolve, reject) => {
    const onAbort = () => reject(new DOMException("Aborted", "AbortError"));
    signal?.addEventListener("abort", onAbort, { once: true });
    hold(label).then(() => {
      signal?.removeEventListener("abort", onAbort);
      if (signal?.aborted) {
        reject(new DOMException("Aborted", "AbortError"));
      } else {
        resolve();
      }
    });
  });
}

function resetClientState(extra = {}) {
  Object.assign(state, createInitialState(), {
    bundleRootPath: "/bundle-a",
    sourceRootPath: "/bundle-a",
    bundleGeneration: 0,
    networkSettings: {
      consent: "accepted",
      allowUpdateChecks: true,
      mode: "automatic",
      detectedCost: "unconstrained",
    },
    manifest: {
      id: "wgs-extract",
      displayName: "WGS Extract",
      pages: [
        {
          id: "main",
          title: "Main",
          sections: [
            {
              id: "inputs",
              title: "Inputs",
              controls: [
                { id: "bam_path", kind: "path", label: "BAM" },
                { id: "vcf_path", kind: "path", label: "VCF" },
              ],
            },
          ],
        },
      ],
    },
    labels: {
      ...createInitialState().labels,
      terminalProcessErrorTitle: "Process error",
      setupTitle: "Setup",
      setupRunningTitle: "Running setup...",
      resultCardTitle: "Result card",
      resultCardSourceFormat: "Shown from %{file}",
      resultCardCloseTitle: "Close",
      jobsHistoryCardUnavailable: "Card unavailable",
    },
    ...extra,
  });
  completeBundleInstall();
  clearDataSourceCache();
  clearActionPrecheckCache();
  clearStorageSummaryCache();
  clearSetupPreflight();
  closeResultCard();
  for (const child of [...fakeBody.children]) {
    if (child !== fakeApp) child.remove();
  }
  fakeApp.replaceChildren();
  fakeApp.inert = false;
  fakeApp.style = {};
  delete fakeApp.dataset.bundleSwitching;
  drainAnimationFrames();
}

function assertAllFulfilled(outcomes) {
  drainAnimationFrames();
  for (const [name, outcome] of Object.entries(outcomes)) {
    assert.equal(outcome.status, "fulfilled", `${name} rejected: ${outcome.reason?.stack ?? outcome.reason}`);
  }
}

test("#2294: ensureStorageSummary ABA key interleaving never lets a stale first response overwrite the fresh key", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  // Stale first k1 replies with an error, then with a success: each branch of ensureStorageSummary needs its own generation check.
  for (const staleFirstReply of ["error", "success"]) {
    const schedules = await exploreSchedules(({ hold }) => {
      resetClientState();
      let requestNumber = 0;
      const settled = new Map();
      const waitSettled = (tag) => {
        if (!settled.has(tag)) settled.set(tag, Promise.withResolvers());
        return settled.get(tag).promise;
      };
      const markSettled = (tag) => {
        if (!settled.has(tag)) settled.set(tag, Promise.withResolvers());
        settled.get(tag).resolve();
      };
      let req1Done = false;
      let req3Started = false;
      let loadingClearedWhileReq3Active = false;
      const req1Dispatched = Promise.withResolvers();
      const req2Dispatched = Promise.withResolvers();

      handleFetch = async (url) => {
        assert.equal(url, "/api/storage/summary");
        const id = ++requestNumber;
        const tag = `summary-${id}`;
        if (id === 1) req1Dispatched.resolve();
        if (id === 2) req2Dispatched.resolve();
        await hold(`${tag}:reply`);
        if (id === 1) {
          req1Done = true;
          // A stale req1 failure must neither populate failedStorageSummaryKey nor clear req3's loading flag;
          // a stale req1 success must not replace req3's summary.
          if (staleFirstReply === "error") return jsonResponse({ error: "stale timeout" }, 500);
          return jsonResponse({ totalBytes: 100, freeBytes: 50, entries: [] });
        }
        return jsonResponse({ totalBytes: id * 100, freeBytes: id * 50, entries: [] });
      };

      return {
        operations: {
          firstK1: async () => {
            ensureStorageSummary("k1", () => {
              if (req3Started && !state.storageSummary) loadingClearedWhileReq3Active = true;
              markSettled("firstK1");
            });
            await req1Dispatched.promise;
          },
          middleK2: async () => {
            await req1Dispatched.promise;
            ensureStorageSummary("k2", () => markSettled("middleK2"));
            await req2Dispatched.promise;
          },
          freshK1: async () => {
            await req2Dispatched.promise;
            req3Started = true;
            ensureStorageSummary("k1", () => markSettled("freshK1"));
            await waitSettled("freshK1");
          },
        },
        check(outcomes) {
          assertAllFulfilled(outcomes);
          assert.equal(req1Done, true);
          assert.equal(loadingClearedWhileReq3Active, false, "stale first k1 must not clear loadingStorageSummary while fresh k1 is still active");
          assert.equal(state.storageSummaryKey, "k1");
          assert.equal(state.loadingStorageSummary, false);
          assert.equal(state.storageSummary?.totalBytes, 300, `fresh k1 response must win over stale k1 ${staleFirstReply}`);
        },
      };
    });
    assert.ok(schedules >= 6, `expected >= 6 ${staleFirstReply} schedules, got ${schedules}`);
  }
});

test("#2294: resolveSetupPreflight and ensureSetupPreflight preserve foreground warning across both start orders", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  let sawBgFirst = false;
  let sawFgFirst = false;
  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState({
      manifest: {
        id: "wgs-extract",
        displayName: "WGS Extract",
        pages: [],
        setup: { initialInstallSizeGB: 8 },
      },
    });
    const bgSettled = Promise.withResolvers();
    const fgController = new AbortController();
    let fgResult = null;
    let bgStarted = false;

    handleFetch = async (url, init) => {
      assert.equal(url, "/api/precheck");
      const isForeground = init?.signal === fgController.signal;
      if (!isForeground) {
        bgStarted = true;
        try {
          await abortableHold(hold, "bg:reply", init?.signal);
          return jsonResponse({ severity: "info", message: "stale background ok" });
        } finally {
          queueMicrotask(() => bgSettled.resolve());
        }
      }
      await abortableHold(hold, "fg:reply", init?.signal);
      return jsonResponse({ severity: "warning", message: "Low disk space" });
    };

    return {
      operations: {
        background: async () => {
          ensureSetupPreflight();
          if (bgStarted) await bgSettled.promise;
        },
        foreground: async () => {
          fgResult = await resolveSetupPreflight(fgController.signal);
        },
      },
      check(outcomes, trace) {
        assertAllFulfilled(outcomes);
        if (trace.indexOf("background:start") < trace.indexOf("foreground:start")) sawBgFirst = true;
        else sawFgFirst = true;
        assert.equal(fgResult?.severity, "warning", "foreground preflight warning must never be discarded as null");
        assert.equal(fgResult?.message, "Low disk space");
        assert.equal(state.setupPreflight?.severity, "warning");
        assert.equal(state.setupPreflight?.message, "Low disk space");
        assert.equal(state.setupPreflightError, "");
        assert.equal(state.loadingSetupPreflight, false);
      },
    };
  });
  assert.equal(sawBgFirst, true, "must explore background-first schedules");
  assert.equal(sawFgFirst, true, "must explore foreground-first schedules");
  assert.ok(schedules >= 4, `expected >= 4 schedules, got ${schedules}`);
});

test("#2294: bundle switch aborting runSetup during fetchNetworkSettings never blocks the replacement bundle's runSetup", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();
    let settingsCalls = 0;
    const setupStreams = [];
    const oldSettingsStarted = Promise.withResolvers();

    handleFetch = async (url, init) => {
      if (url === "/api/path/pick") return jsonResponse({ path: "/bundle-b" });
      if (url === "/api/bundle/load") {
        await hold("bundle-load:reply");
        return jsonResponse({ bundleRootPath: "/bundle-b", bundleGeneration: 1 });
      }
      if (url === "/api/network-settings") {
        const call = ++settingsCalls;
        if (call === 1) {
          oldSettingsStarted.resolve();
          await abortableHold(hold, "old-settings:reply", init?.signal);
        } else {
          await abortableHold(hold, "new-settings:reply", init?.signal);
        }
        return jsonResponse(state.networkSettings);
      }
      if (url === "/api/setup/stream") {
        const gen = Number(init?.headers?.["x-wgse-bundle-generation"]);
        setupStreams.push(gen);
        const lines = [
          { type: "complete", result: { status: "succeeded", results: [] } },
        ];
        return new Response(lines.map((line) => JSON.stringify(line)).join("\n"));
      }
      if (url === "/api/state/save") {
        return jsonResponse({});
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    return {
      operations: {
        oldSetup: () => runSetup(true),
        switchAndNewSetup: async () => {
          await oldSettingsStarted.promise;
          await loadBundleFromPicker(async () => {
            state.bundleRootPath = "/bundle-b";
            state.sourceRootPath = "/bundle-b";
            state.bundleGeneration = 1;
            completeBundleInstall();
            return true;
          });
          await runSetup(true);
        },
      },
      check(outcomes, trace) {
        assertAllFulfilled(outcomes);
        assert.equal(state.bundleRootPath, "/bundle-b");
        const oldRepliedBeforeSwitch = trace.indexOf("old-settings:reply") !== -1
          && trace.indexOf("old-settings:reply") < trace.indexOf("switchAndNewSetup:start");
        const expectedStreams = oldRepliedBeforeSwitch ? [0, 1] : [1];
        assert.deepEqual(
          setupStreams,
          expectedStreams,
          "replacement bundle setup must always run and old bundle setup must never start once switch begins",
        );
        assert.equal(state.setupRun?.status, "succeeded");
      },
    };
  });
  assert.ok(schedules >= 2, `expected >= 2 schedules, got ${schedules}`);
});

test("#2294: network-settings refreshConnectionCost never overwrites a newer unchanged refresh or a user save", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  const root = new FakeElement("div");
  const modeSelect = new FakeSelectElement();
  modeSelect.dataset.networkSetting = "mode";
  modeSelect.value = "automatic";
  root.append(modeSelect);
  bindNetworkSettings(root);

  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();
    // Reset visibility edge so syncNetworkSettingsControls arms visible state cleanly.
    syncNetworkSettingsControls(new FakeElement("div"));
    let getCount = 0;
    const firstRefreshStarted = Promise.withResolvers();
    const secondRefreshStarted = Promise.withResolvers();
    const allSettled = [];

    handleFetch = async (url, init) => {
      assert.equal(url, "/api/network-settings");
      if ((init?.method ?? "GET") === "POST") {
        const p = (async () => {
          await hold("save:reply");
          return jsonResponse({ error: "temporary save failure" }, 500);
        })();
        allSettled.push(p.catch(() => {}));
        return p;
      }
      const id = ++getCount;
      const p = (async () => {
        if (id === 1) {
          firstRefreshStarted.resolve();
          await hold("refresh1:reply");
          // Older stale snapshot from before the network became unconstrained.
          return jsonResponse({ ...state.networkSettings, detectedCost: "constrained" });
        }
        secondRefreshStarted.resolve();
        await hold("refresh2:reply");
        // Newer snapshot matches current state (reference unchanged!).
        return jsonResponse({ ...state.networkSettings, detectedCost: "unconstrained" });
      })();
      allSettled.push(p.catch(() => {}));
      return p;
    };

    return {
      operations: {
        refresh1: async () => {
          syncNetworkSettingsControls(root);
          await firstRefreshStarted.promise;
        },
        refresh2: async () => {
          await firstRefreshStarted.promise;
          fakeWindow.dispatchEvent(new Event("online"));
          await secondRefreshStarted.promise;
        },
        failedSave: async () => {
          await firstRefreshStarted.promise;
          modeSelect.value = "low";
          const ev = new Event("change");
          Object.defineProperty(ev, "target", { value: modeSelect });
          root.dispatchEvent(ev);
        },
      },
      async check(outcomes, trace) {
        await Promise.all(allSettled);
        assertAllFulfilled(outcomes);
        const r1Reply = trace.indexOf("refresh1:reply");
        const r2Start = trace.indexOf("refresh2:start");
        const saveStart = trace.indexOf("failedSave:start");
        const refresh1WasSuperseded = (r2Start !== -1 && r2Start < r1Reply) || (saveStart !== -1 && saveStart < r1Reply);
        if (refresh1WasSuperseded) {
          assert.equal(
            state.networkSettings.detectedCost,
            "unconstrained",
            "stale refresh1 must not overwrite newer refresh2 or follow a failed save",
          );
        }
      },
    };
  });
  syncNetworkSettingsControls(new FakeElement("div"));
  assert.ok(schedules >= 6, `expected >= 6 schedules, got ${schedules}`);
});

test("#2294: overlapping missingPrerequisites checks keep checkingPrerequisites true until every in-flight check settles", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();
    const refA = { pageID: "main", sectionID: "s", actionID: "a" };
    const refB = { pageID: "main", sectionID: "s", actionID: "b" };
    const context = { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} };
    let inFlight = 0;
    let clearedTooEarly = false;

    handleFetch = async (url, init) => {
      assert.equal(url, "/api/prerequisites");
      const { action } = JSON.parse(init.body);
      inFlight += 1;
      await hold(`prereq-${action.actionID}:reply`);
      inFlight -= 1;
      return jsonResponse({ missing: [] });
    };

    const runOne = async (ref) => {
      await missingPrerequisites(context, ref);
      if (inFlight > 0 && !state.checkingPrerequisites) {
        clearedTooEarly = true;
      }
    };

    return {
      operations: {
        checkA: () => runOne(refA),
        checkB: () => runOne(refB),
      },
      check(outcomes) {
        assertAllFulfilled(outcomes);
        assert.equal(clearedTooEarly, false, "state.checkingPrerequisites must stay true while another check is still in flight");
        assert.equal(state.checkingPrerequisites, false, "state.checkingPrerequisites must be false once all checks finish");
      },
    };
  });
  assert.ok(schedules >= 6, `expected >= 6 schedules, got ${schedules}`);
});

test("#2294: closeResultCard invalidates in-flight openResultCard / openHistoryResultCard across every ordering", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();

    handleFetch = async (url, init) => {
      const body = JSON.parse(init.body);
      const tag = url === "/api/result/card" ? `card:${body.path}` : `history:${body.id}`;
      await hold(`${tag}:reply`);
      if (url === "/api/result/card") {
        return jsonResponse({ path: body.path, name: "a.card.html", html: "<p>A</p>" });
      }
      return jsonResponse({ path: "/history/b.card.html", name: "b.card.html", html: "<p>B</p>" });
    };

    return {
      operations: {
        openFile: () => openResultCard("/results/a.card.html", state.labels),
        openHistory: () => openHistoryResultCard("job-2", state.labels),
        close: () => {
          closeResultCard();
        },
      },
      check(outcomes, trace) {
        assertAllFulfilled(outcomes);
        const modals = fakeBody.children.filter((node) => node.className.includes("result-card-backdrop"));
        assert.ok(modals.length <= 1, `at most one result card modal may be open, saw ${modals.length}`);
        assert.equal(getEventListeners(fakeDocument, "keydown").length, modals.length, "keydown listener count must match open modal count");
        const closeAt = trace.indexOf("close:start");
        const fileAt = trace.indexOf("openFile:start");
        const historyAt = trace.indexOf("openHistory:start");
        const latestStart = Math.max(closeAt, fileAt, historyAt);
        if (latestStart === closeAt) {
          assert.equal(modals.length, 0, "closeResultCard started last must leave no card open");
        } else if (latestStart === fileAt) {
          assert.equal(modals.length, 1);
          assert.equal(modals[0].querySelector("iframe")?.title ?? modals[0].children[0]?.children[1]?.title, "a.card.html");
        } else {
          assert.equal(modals.length, 1);
          assert.equal(modals[0].querySelector("iframe")?.title ?? modals[0].children[0]?.children[1]?.title, "b.card.html");
        }
      },
    };
  });
  assert.ok(schedules >= 20, `expected >= 20 schedules, got ${schedules}`);
});

test("#2294: dismissing an open result card via Close button or Escape invalidates a pending replacement card", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  for (const dismissal of ["close-button", "escape"]) {
    const schedules = await exploreSchedules(({ hold }) => {
      resetClientState();
      const cardAOpened = Promise.withResolvers();

      handleFetch = async (url, init) => {
        const body = JSON.parse(init.body);
        if (url === "/api/result/card") {
          return jsonResponse({ path: body.path, name: "a.card.html", html: "<p>A</p>" });
        }
        await hold("cardB:reply");
        return jsonResponse({ path: "/history/b.card.html", name: "b.card.html", html: "<p>B</p>" });
      };

      return {
        operations: {
          openA: async () => {
            await openResultCard("/results/a.card.html", state.labels);
            cardAOpened.resolve();
          },
          openB: async () => {
            await cardAOpened.promise;
            await openHistoryResultCard("job-2", state.labels);
          },
          dismissA: async () => {
            await cardAOpened.promise;
            const modal = fakeBody.children.find((node) => node.className.includes("result-card-backdrop"));
            if (!modal) return;
            if (dismissal === "close-button") {
              const closeBtn = modal.querySelectorAll("button").find((btn) => btn.textContent === "Close");
              assert.ok(closeBtn, "expected Close button in open result card");
              closeBtn.dispatchEvent(new Event("click"));
            } else {
              const ev = new Event("keydown");
              ev.key = "Escape";
              fakeDocument.dispatchEvent(ev);
            }
          },
        },
        check(outcomes, trace) {
          assertAllFulfilled(outcomes);
          const modals = fakeBody.children.filter((node) => node.className.includes("result-card-backdrop"));
          assert.equal(getEventListeners(fakeDocument, "keydown").length, modals.length);
          const dismissAt = trace.indexOf("dismissA:start");
          const openBAt = trace.indexOf("openB:start");
          if (dismissAt > openBAt) {
            assert.equal(modals.length, 0, `${dismissal} after openB started must invalidate pending card B`);
          } else {
            assert.equal(modals.length, 1, "openB started after dismissA must display card B");
            assert.equal(modals[0].children[0]?.children[1]?.title, "b.card.html");
          }
        },
      };
    });
    assert.ok(schedules >= 3, `expected >= 3 schedules for ${dismissal}, got ${schedules}`);
  }
});

test("#2294: Tauri updater applyMenuCheckResult during checkForUpdates never defeats download exclusion or leaks bytesRid", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));
  t.after(() => { delete fakeWindow.__TAURI__; });

  let sawMenuDuringChecking = 0;
  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();
    Object.assign(state.update, {
      supported: true,
      checked: true,
      status: "available",
      currentVersion: "1.0.0",
      availableVersion: "1.1.0",
      updateRid: 7,
      bytesRid: null,
    });
    let activeNativeOps = 0;
    let maxNativeOverlap = 0;
    const allocatedBytesRids = [];

    handleFetch = async () => {
      await hold("network:reply");
      return jsonResponse(state.networkSettings);
    };

    fakeWindow.__TAURI__ = {
      core: {
        invoke: async (command, args) => {
          activeNativeOps += 1;
          maxNativeOverlap = Math.max(maxNativeOverlap, activeNativeOps);
          try {
            if (command === "gfc_update_download") {
              await hold("download:reply");
              const bytesRid = args.updateRid * 10;
              allocatedBytesRids.push({ updateRid: args.updateRid, bytesRid });
              return { bytesRid };
            }
            if (command === "gfc_update_check") {
              await hold("check:reply");
              return { currentVersion: "1.0.0", availableVersion: "1.2.0", updateRid: 11, body: "v1.2" };
            }
            throw new Error(`Unexpected Tauri command: ${command}`);
          } finally {
            activeNativeOps -= 1;
          }
        },
      },
      event: { listen: async () => () => {} },
    };

    return {
      operations: {
        recheck: () => checkForUpdates(),
        menuNoUpdate: () => {
          const statusBefore = state.update.status;
          applyMenuCheckResult({ currentVersion: "1.0.0", availableVersion: "" });
          if (statusBefore === "checking") {
            sawMenuDuringChecking += 1;
            assert.equal(
              state.update.status,
              "checking",
              "applyMenuCheckResult must preserve checking status while gfc_update_check is in flight",
            );
          }
        },
        download: () => downloadUpdate("user"),
      },
      check(outcomes) {
        assertAllFulfilled(outcomes);
        assert.ok(maxNativeOverlap <= 1, "native check and download must never overlap even if a menu check result arrives mid-check");
        if (state.update.bytesRid != null) {
          assert.equal(state.update.bytesRid, state.update.updateRid * 10, "retained bytesRid must match active updateRid");
        } else {
          const downloadedAfterReplace = allocatedBytesRids.filter((entry) => entry.updateRid !== 7);
          assert.equal(downloadedAfterReplace.length, 0);
        }
      },
    };
  });
  assert.ok(sawMenuDuringChecking > 0, "must exercise applyMenuCheckResult while status is checking");
  assert.ok(schedules >= 12, `expected >= 12 schedules, got ${schedules}`);
});

test("#2294: Tauri updater checkForUpdates never clobbers an active downloadUpdate or mismatches updateRid/bytesRid", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();
    Object.assign(state.update, {
      supported: true,
      checked: true,
      status: "available",
      currentVersion: "1.0.0",
      availableVersion: "1.1.0",
      updateRid: 7,
      bytesRid: null,
    });
    const downloads = [];
    const checks = [];
    let activeNativeOps = 0;
    let maxNativeOverlap = 0;

    handleFetch = async () => {
      await hold("network:reply");
      return jsonResponse(state.networkSettings);
    };

    fakeWindow.__TAURI__ = {
      core: {
        invoke: async (command, args) => {
          activeNativeOps += 1;
          maxNativeOverlap = Math.max(maxNativeOverlap, activeNativeOps);
          try {
            if (command === "gfc_update_download") {
              downloads.push(args.updateRid);
              await hold("download:reply");
              return { bytesRid: args.updateRid * 10 };
            }
            if (command === "gfc_update_check") {
              checks.push(args);
              await hold("check:reply");
              return { currentVersion: "1.0.0", availableVersion: "1.2.0", updateRid: 11, body: "v1.2" };
            }
            throw new Error(`Unexpected Tauri command: ${command}`);
          } finally {
            activeNativeOps -= 1;
          }
        },
      },
      event: { listen: async () => () => {} },
    };

    return {
      operations: {
        download1: () => downloadUpdate("user"),
        download2: () => downloadUpdate("user"),
        recheck: () => checkForUpdates(),
      },
      check(outcomes) {
        assertAllFulfilled(outcomes);
        assert.equal(maxNativeOverlap, 1, "gfc_update_check and gfc_update_download must never overlap in flight");
        assert.equal(
          new Set(downloads).size,
          downloads.length,
          `each updateRid must be downloaded at most once, saw [${downloads.join(", ")}]`,
        );
        if (state.update.bytesRid != null) {
          assert.equal(
            state.update.bytesRid,
            state.update.updateRid * 10,
            `bytesRid (${state.update.bytesRid}) must match updateRid (${state.update.updateRid})`,
          );
          assert.equal(state.update.status, "downloaded");
        } else {
          assert.equal(state.update.status, "available");
          assert.equal(state.update.updateRid, 11);
        }
      },
    };
  });
  delete fakeWindow.__TAURI__;
  assert.ok(schedules >= 20, `expected >= 20 schedules, got ${schedules}`);
});

test("#2294: Tauri updater installUpdate awaiting stopRunningSetup never races with checkForUpdates to install mismatched resources", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));
  let previousStopper;
  let capturedPreviousStopper = false;
  t.after(() => {
    if (capturedPreviousStopper) registerSetupStopper(previousStopper);
    delete fakeWindow.__TAURI__;
  });

  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();
    Object.assign(state.update, {
      supported: true,
      checked: true,
      status: "downloaded",
      currentVersion: "1.0.0",
      availableVersion: "1.1.0",
      updateRid: 7,
      bytesRid: 70,
    });
    const installs = [];

    const replaced = registerSetupStopper(async () => {
      await hold("stop-setup:done");
    });
    if (!capturedPreviousStopper) {
      previousStopper = replaced;
      capturedPreviousStopper = true;
    }

    handleFetch = async () => {
      await hold("network:reply");
      return jsonResponse(state.networkSettings);
    };

    fakeWindow.__TAURI__ = {
      core: {
        invoke: async (command, args) => {
          if (command === "gfc_update_install") {
            installs.push(args);
            await hold("install:reply");
            return undefined;
          }
          if (command === "gfc_update_check") {
            await hold("check:reply");
            return { currentVersion: "1.0.0", availableVersion: "1.2.0", updateRid: 11, body: "v1.2" };
          }
          throw new Error(`Unexpected Tauri command: ${command}`);
        },
      },
      event: { listen: async () => () => {} },
    };

    return {
      operations: {
        install: () => installUpdate(),
        recheck: () => checkForUpdates(),
      },
      check(outcomes) {
        assertAllFulfilled(outcomes);
        for (const call of installs) {
          assert.equal(call.updateRid, 7);
          assert.equal(call.bytesRid, 70, "install must never pass null or mismatched bytesRid");
        }
        assert.ok(
          installs.length === 1 || (state.update.updateRid === 11 && state.update.bytesRid === null),
          "either original resources installed cleanly or replacement check ran before install started",
        );
      },
    };
  });
  assert.ok(schedules >= 6, `expected >= 6 schedules, got ${schedules}`);
});

test("#3144: a delayed gene fix cannot replace the next bundle's VCF", async (t) => {
  const { openGenePage, closeGenePage } = await import("../dist/web/src/client/gene-page.js");
  resetClientState();
  t.after(closeGenePage);
  const pane = new FakeElement("section");
  const form = new FakeFormElement();
  const vcf = new FakeInputElement();
  form.elementsMap.set("vcf", vcf);
  const button = new FakeElement("button");
  button.dataset.geneFix = "";
  button.dataset.fixCode = "vcf_missing";
  pane.append(button);
  pane.querySelector = (selector) => selector === "[data-gene-form]" ? form
    : selector === "[data-prerequisites-dialog]" ? null : new FakeElement();
  t.mock.method(fakeDocument, "createElement", () => pane);
  const fix = Promise.withResolvers();
  let signal;
  let opens = 0;
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/api/gene/fix") {
      signal = init.signal;
      return fix.promise;
    }
    assert.equal(url, "/api/gene/open");
    opens++;
    return jsonResponse({ document: {
      gene: { symbol: "BRCA1" }, build: "hg38", transcripts: { items: [] },
      notices: [], coverage: { status: "missing" }, variants: { status: "missing" },
    } });
  });
  openGenePage(fakeApp);
  form.dispatchEvent(new Event("submit"));
  await new Promise(setImmediate);
  const click = new Event("click");
  Object.defineProperty(click, "target", { value: button });
  pane.dispatchEvent(click);
  assert.equal(button.disabled, true);
  closeGenePage();
  beginBundleSwitch();
  resetClientState({ bundleGeneration: 1, fieldValues: { vcf_path: "other.vcf" } });
  fix.resolve(jsonResponse({ ok: true, vcfPath: "old.vcf" }));
  await new Promise(setImmediate);
  assert.equal(state.fieldValues.vcf_path, "other.vcf");
  assert.equal(vcf.value, "");
  assert.equal(opens, 1);
  assert.equal(signal.aborted, true);
});

test("#2294: gene-page prerequisites controller drops stale responses across supersede, cancel, and bundle switch", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  for (const interruption of ["cancel", "switch"]) {
    let totalReady = 0;
    const schedules = await exploreSchedules(({ hold }) => {
      resetClientState({
        manifest: {
          id: "wgs-extract",
          displayName: "WGS Extract",
          pages: [],
          prerequisites: {
            command: { executable: "wgsextract", arguments: ["tools", "needs"] },
            executables: { wgsextract: [] },
            kindLabels: {},
          },
        },
      });
      const readyGenes = [];
      const pendingGenes = [];
      let switched = false;

      handleFetch = async (url, init) => {
        assert.equal(url, "/api/gene/prerequisites");
        const body = JSON.parse(init.body);
        await abortableHold(hold, `gene-${body.gene}:reply`, init?.signal);
        return jsonResponse({ missing: [] });
      };

      const controller = createGenePrerequisitesController({
        onChecking: () => {},
        onPending: (pending) => { if (pending) pendingGenes.push(pending.inputs.gene); },
        onInstallStart: () => {},
        onInstallOutput: () => {},
        onInstallEnd: () => {},
        onProblem: () => {},
        onReady: (inputs) => {
          if (switched) throw new Error(`stale onReady(${inputs.gene}) fired after bundle switch`);
          readyGenes.push(inputs.gene);
        },
      });

      return {
        operations: {
          runFirst: () => controller.run({ gene: "BRCA1", alignment: "", vcf: "", minDepth: null }),
          runSecond: () => controller.run({ gene: "BRCA2", alignment: "", vcf: "", minDepth: null }),
          interrupt: () => {
            if (interruption === "cancel") {
              controller.cancel();
              return;
            }
            const guard = beginBundleSwitch();
            guard.commit();
            switched = true;
            state.bundleRootPath = "/bundle-b";
            state.bundleGeneration = 1;
            guard.finish(true);
          },
        },
        check(outcomes, trace) {
          assertAllFulfilled(outcomes);
          assert.deepEqual(pendingGenes, []);
          totalReady += readyGenes.length;
          const firstAt = trace.indexOf("runFirst:start");
          const secondAt = trace.indexOf("runSecond:start");
          const interruptAt = trace.indexOf("interrupt:start");
          const brca1Reply = trace.indexOf("gene-BRCA1:reply");
          const brca2Reply = trace.indexOf("gene-BRCA2:reply");
          const expectedReady = (startAt, otherStartAt, replyAt) => {
            if (replyAt === -1) return false;
            if (otherStartAt > startAt && otherStartAt < replyAt) return false;
            if (interruption === "switch" && interruptAt < replyAt) return false;
            if (interruption === "cancel" && interruptAt > startAt && interruptAt < replyAt) return false;
            return true;
          };
          assert.equal(
            readyGenes.includes("BRCA1"),
            expectedReady(firstAt, secondAt, brca1Reply),
            `BRCA1 readiness mismatch for ${interruption}`,
          );
          assert.equal(
            readyGenes.includes("BRCA2"),
            expectedReady(secondAt, firstAt, brca2Reply),
            `BRCA2 readiness mismatch for ${interruption}`,
          );
        },
      };
    });
    assert.ok(totalReady > 0, `expected at least one non-interrupted request to become ready in ${interruption} mode`);
    assert.ok(schedules >= 12, `expected >= 12 schedules for ${interruption}, got ${schedules}`);
  }
});

test("#2294: openBrowserPathPicker overlapping directory loads never let an older listing overwrite a newer directory", async () => {
  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();
    const rootListing = {
      entries: [
        { name: "dirA", kind: "directory", root: "r1", path: "dirA" },
        { name: "dirB", kind: "directory", root: "r1", path: "dirB" },
      ],
    };
    const rootReady = Promise.withResolvers();
    let dirButtons = [];
    let dialogRef;
    const origFocus = FakeElement.prototype.focus;
    FakeElement.prototype.focus = function focusProbe() {
      origFocus.call(this);
      if (dirButtons.length === 0) {
        dialogRef = fakeBody.children.find((node) => node.tagName === "DIALOG");
        const found = dialogRef?.querySelectorAll("button").filter((btn) => btn.textContent === "dirA" || btn.textContent === "dirB") ?? [];
        if (found.length === 2) {
          dirButtons = found;
          rootReady.resolve();
        }
      }
    };

    const pickerPromise = openBrowserPathPicker("browse", {
      title: "Choose file",
      text: (key) => key,
      browse: async (url, signal) => {
        if (!url.includes("path=")) {
          return rootListing;
        }
        const dir = url.includes("dirA") ? "dirA" : "dirB";
        await abortableHold(hold, `browse-${dir}:reply`, signal);
        return {
          entries: [{ name: `${dir}-file.bam`, kind: "file", root: "r1", path: `${dir}/${dir}-file.bam` }],
        };
      },
    });

    const clickDir = async (name) => {
      await rootReady.promise;
      const btn = dirButtons.find((entry) => entry.textContent === name);
      assert.ok(btn, `expected button for ${name}`);
      btn.dispatchEvent(new Event("click"));
    };

    return {
      operations: {
        openDirA: () => clickDir("dirA"),
        openDirB: () => clickDir("dirB"),
      },
      async check(outcomes, trace) {
        FakeElement.prototype.focus = origFocus;
        assertAllFulfilled(outcomes);
        const content = dialogRef.children[1];
        const headingText = content.children[0]?.textContent ?? "";
        const lastClicked = trace.indexOf("openDirA:start") > trace.indexOf("openDirB:start") ? "dirA" : "dirB";
        assert.equal(headingText, lastClicked, `expected heading for ${lastClicked}, got ${headingText}`);
        const fileButtons = content.querySelectorAll("button").map((btn) => btn.textContent);
        assert.ok(
          fileButtons.includes(`${lastClicked}-file.bam`),
          `expected ${lastClicked}-file.bam in [${fileButtons.join(", ")}]`,
        );
        dialogRef.close();
        assert.equal(await pickerPromise, null);
      },
    };
  });
  assert.ok(schedules >= 2, `expected >= 2 schedules, got ${schedules}`);
});

test("#2294: stream-slots reserveStream admission, release, and abort preserve the 4-slot cap with zero leaks under sameTick", async (t) => {
  const activeCleanup = [];
  t.after(() => {
    while (activeCleanup.length) activeCleanup.pop()();
  });
  const schedules = await exploreSchedules(({ hold }) => {
    const activeHolders = [];
    for (let i = 0; i < 4; i++) {
      const release = reserveStream();
      assert.equal(typeof release, "function", "first 4 slots must be acquired synchronously");
      activeHolders.push(release);
      activeCleanup.push(release);
    }
    let concurrent = 4;
    let peak = 4;
    const abortA = new AbortController();
    const waitA = Promise.resolve(reserveStream(abortA.signal));
    waitA.catch(() => {});
    const waitB = Promise.resolve(reserveStream());

    const releaseOne = (fn) => {
      const idx = activeCleanup.indexOf(fn);
      if (idx >= 0) activeCleanup.splice(idx, 1);
      concurrent -= 1;
      fn();
    };

    const runWaiter = async (label, promise) => {
      const release = await promise;
      activeCleanup.push(release);
      concurrent += 1;
      peak = Math.max(peak, concurrent);
      await hold(`${label}:running`);
      releaseOne(release);
    };

    return {
      operations: {
        releaseInitial: async () => {
          // Release two slots in two held steps, then drain the remaining two together.
          await hold("holder:release1");
          releaseOne(activeHolders.pop());
          await hold("holder:release2");
          while (activeHolders.length) releaseOne(activeHolders.pop());
        },
        waiters: async () => {
          const [resA, resB] = await Promise.allSettled([
            runWaiter("waiterA", waitA),
            runWaiter("waiterB", waitB),
          ]);
          assert.equal(resB.status, "fulfilled", `waiterB failed: ${resB.reason}`);
          return resA.status;
        },
        cancelA: () => {
          abortA.abort(new DOMException("Cancelled", "AbortError"));
        },
      },
      check(outcomes) {
        assertAllFulfilled(outcomes);
        assert.ok(peak <= 4, `stream concurrency exceeded limit 4 (peak ${peak})`);
        assert.equal(concurrent, 0, "all acquired stream slots must be released");
        const probe = [];
        for (let i = 0; i < 4; i++) {
          const release = reserveStream();
          assert.equal(typeof release, "function", `slot ${i + 1}/4 leaked after schedule`);
          probe.push(release);
        }
        for (const release of probe) release();
      },
    };
  }, { sameTick: true, maxSchedules: 2_000 });
  assert.ok(schedules >= 20, `expected >= 20 schedules, got ${schedules}`);
});

test("#2294: streamCommand + requestStopJob confirmation across queue/onRequest/stop-available/complete preserves stop and terminal invariants", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));
  const cleanupSlots = [];
  t.after(() => {
    while (cleanupSlots.length) cleanupSlots.pop()();
  });

  let sawQueuedAbort = 0;
  let sawServerStop = 0;
  let sawSuccess = 0;

  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();
    const holders = [];
    for (let i = 0; i < 4; i++) {
      const release = reserveStream();
      assert.equal(typeof release, "function");
      holders.push(release);
      cleanupSlots.push(release);
    }
    const releaseHolders = () => {
      while (holders.length) {
        const fn = holders.pop();
        const idx = cleanupSlots.indexOf(fn);
        if (idx >= 0) cleanupSlots.splice(idx, 1);
        fn();
      }
    };

    const action = { id: "inspect", title: "Inspect", command: { executable: "wgsextract", arguments: ["qc", "info"] } };
    const context = { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} };
    let stopRequests = 0;
    let askOpenedDialog = false;
    let confirmedBeforeComplete = false;
    let completeSent = false;

    handleFetch = async (url, init) => {
      if (url === "/api/run/stop") {
        stopRequests += 1;
        await hold("stop:reply");
        return jsonResponse({});
      }
      assert.equal(url, "/api/run/stream");
      const encoder = new TextEncoder();
      const body = new ReadableStream({
        async start(controller) {
          await hold("event:stop-available");
          if (init?.signal?.aborted) {
            controller.error(new DOMException("Aborted", "AbortError"));
            return;
          }
          controller.enqueue(encoder.encode(`${JSON.stringify({ type: "stop-available" })}\n`));
          controller.enqueue(encoder.encode(`${JSON.stringify({ type: "start", command: "wgsextract qc info", jobID: "j1" })}\n`));
          await hold("event:complete");
          completeSent = true;
          if (init?.signal?.aborted) {
            controller.error(new DOMException("Aborted", "AbortError"));
            return;
          }
          const finalEvent = stopRequests > 0
            ? { type: "cancelled" }
            : { type: "complete", result: { exitCode: 0, command: "wgsextract qc info" } };
          controller.enqueue(encoder.encode(`${JSON.stringify(finalEvent)}\n`));
          controller.close();
        },
      });
      return new Response(body, { status: 200 });
    };

    const runPromise = streamCommand(action, context, "/api/run/stream", {
      action: { pageID: "main", sectionID: "s", actionID: "inspect" },
      context,
    });
    const tabID = state.terminalEntries.at(-1)?.id;
    assert.ok(tabID, "queued job must create a terminal entry synchronously");

    return {
      operations: {
        admitAndRun: async () => {
          releaseHolders();
          await runPromise;
        },
        askStop: () => {
          requestStopJob(tabID);
          if (state.pendingConfirmation) askOpenedDialog = true;
        },
        confirmStop: async () => {
          if (state.pendingConfirmation && !completeSent) confirmedBeforeComplete = true;
          await confirmPending();
        },
      },
      check(outcomes, trace) {
        releaseHolders();
        assertAllFulfilled(outcomes);
        assert.equal(runningJobControls.size, 0, "runningJobControls must not leak after streamCommand finishes");
        const entry = state.terminalEntries.find((item) => item.id === tabID);
        assert.ok(entry, "job terminal entry must exist");
        assert.ok(stopRequests <= 1, `at most one /api/run/stop request may fire, saw ${stopRequests}`);
        const admitAt = trace.indexOf("admitAndRun:start");
        const confirmAt = trace.indexOf("confirmStop:start");
        if (askOpenedDialog && confirmedBeforeComplete) {
          if (confirmAt < admitAt) {
            assert.equal(entry.kind, "cancelled", "confirming stop while queued must cancel locally");
            assert.equal(stopRequests, 0, "queued local abort must not call /api/run/stop");
            sawQueuedAbort += 1;
          } else {
            assert.equal(stopRequests, 1, "confirming stop after admission (including before stop-available) must send /api/run/stop");
            assert.equal(entry.kind, "cancelled", "server-stopped job must end cancelled");
            sawServerStop += 1;
          }
        } else {
          assert.equal(entry.kind, "success", "unconfirmed or post-completion job must end in success");
          assert.equal(stopRequests, 0, "unconfirmed or post-completion job must not send /api/run/stop");
          sawSuccess += 1;
        }
      },
    };
  });
  assert.ok(sawQueuedAbort > 0, "must prove queued local stop cancellation path");
  assert.ok(sawServerStop > 0, "must prove admitted server /api/run/stop path (including onRequest -> stop-available handoff)");
  assert.ok(sawSuccess > 0, "must prove unconfirmed/post-completion job succeeds cleanly");
  assert.ok(schedules >= 12, `expected >= 12 schedules, got ${schedules}`);
});

test("#2294: setFieldValues multi-field selection queue preserves order on failed bundle switch and drops stale writes on committed switch", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  for (const outcome of ["failure", "commit"]) {
    const schedules = await exploreSchedules(({ hold }) => {
      resetClientState();
      let serverGeneration = 0;
      const committed = [];
      const enqueueOrder = [];

      handleFetch = async (url, init) => {
        if (url === "/api/path/pick") return jsonResponse({ path: "/bundle-b" });
        if (url === "/api/bundle/load") {
          await hold(`load:${outcome}`);
          if (outcome === "failure") return jsonResponse({ error: "bad bundle" }, 400);
          serverGeneration = 1;
          return jsonResponse({ bundleRootPath: "/bundle-b", bundleGeneration: 1 });
        }
        assert.equal(url, "/api/state/save");
        const { state: patch, bundleGeneration } = JSON.parse(init.body);
        const bam = patch.fieldValues?.bam_path ?? "";
        const vcf = patch.fieldValues?.vcf_path ?? "";
        await hold(`save-${bam}-${vcf}:reply`);
        if (bundleGeneration !== serverGeneration) {
          return jsonResponse({ error: "bundleStateStale", code: "stale_bundle_generation" }, 412);
        }
        committed.push({ bam_path: bam, vcf_path: vcf });
        return jsonResponse({});
      };

      const pick = (tag) => () => {
        if (state.bundleGeneration !== 0) return Promise.resolve();
        enqueueOrder.push(tag);
        return setFieldValues({ bam_path: `/a/${tag}.bam`, vcf_path: `/a/${tag}.vcf` });
      };

      return {
        operations: {
          select1: pick("1"),
          select2: pick("2"),
          switchBundle: () => loadBundleFromPicker(async () => {
            state.bundleRootPath = "/bundle-b";
            state.sourceRootPath = "/bundle-b";
            state.bundleGeneration = 1;
            state.fieldValues = { bam_path: "/b/initial.bam", vcf_path: "/b/initial.vcf" };
            completeBundleInstall();
            return true;
          }),
        },
        check(outcomes) {
          assertAllFulfilled(outcomes);
          assert.equal(state.bundleStateStale, false);
          if (outcome === "commit") {
            assert.deepEqual(
              state.fieldValues,
              { bam_path: "/b/initial.bam", vcf_path: "/b/initial.vcf" },
              "bundle A multi-field selection must never overwrite bundle B",
            );
          } else {
            assert.equal(state.bundleRootPath, "/bundle-a");
            assert.equal(enqueueOrder.length, 2);
            const [first, second] = enqueueOrder;
            const firstExpected = { bam_path: `/a/${first}.bam`, vcf_path: `/a/${first}.vcf` };
            const secondExpected = { bam_path: `/a/${second}.bam`, vcf_path: `/a/${second}.vcf` };
            const firstIdx = committed.findIndex(
              (entry) => entry.bam_path === firstExpected.bam_path && entry.vcf_path === firstExpected.vcf_path,
            );
            const secondIdx = committed.findIndex(
              (entry, idx) => idx > firstIdx && entry.bam_path === secondExpected.bam_path && entry.vcf_path === secondExpected.vcf_path,
            );
            assert.ok(firstIdx >= 0, `first selection (${first}) complete snapshot must commit on failed switch`);
            assert.ok(secondIdx > firstIdx, `second selection (${second}) complete snapshot must commit after first (${first})`);
            assert.deepEqual(
              { bam_path: state.fieldValues.bam_path, vcf_path: state.fieldValues.vcf_path },
              secondExpected,
              "live multi-field state must match the latest user selection without mixing fields",
            );
            assert.deepEqual(
              committed.at(-1),
              secondExpected,
              "final committed multi-field snapshot must match the latest user selection (never a stale reversed write)",
            );
          }
        },
      };
    }, { maxSchedules: 2_000 });
    assert.ok(schedules >= 10, `expected >= 10 schedules for ${outcome}, got ${schedules}`);
  }
});

test("#2294: ensureDataSource and ensureActionPrecheck drop stale replies across invalidation and bundle switch", async (t) => {
  let handleFetch;
  t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));

  const schedules = await exploreSchedules(({ hold }) => {
    resetClientState();
    const source = { pageID: "main", sectionID: "inputs", controlID: "bam_path" };
    const actionRef = { pageID: "main", sectionID: "inputs", actionID: "run" };
    const context = { fieldValues: { bam_path: "/a/1.bam" }, checkedOptions: {}, configValues: {}, rowValues: {} };
    const dsSettled = Promise.withResolvers();
    const precheckSettled = Promise.withResolvers();

    handleFetch = async (url, init) => {
      if (url === "/api/datasource") {
        try {
          await hold("datasource:reply");
          return jsonResponse({ options: [{ id: "stale-a", label: "Stale A", selected: true }] });
        } finally {
          queueMicrotask(() => dsSettled.resolve());
        }
      }
      if (url === "/api/precheck") {
        try {
          await abortableHold(hold, "precheck:reply", init?.signal);
          return jsonResponse({ severity: "warning", message: "stale precheck" });
        } finally {
          queueMicrotask(() => precheckSettled.resolve());
        }
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    return {
      operations: {
        loadDataSource: async () => {
          if (state.bundleGeneration !== 0) return;
          ensureDataSource("control:bam_path", source, context);
          if (state.loadingDataSources.has("control:bam_path")) await dsSettled.promise;
        },
        loadPrecheck: async () => {
          if (state.bundleGeneration !== 0) return;
          ensureActionPrecheck("precheck:a", actionRef, context);
          if (state.loadingActionPrechecks.has("precheck:a")) await precheckSettled.promise;
        },
        switchBundle: () => {
          const guard = beginBundleSwitch();
          guard.commit();
          clearDataSourceCache();
          clearActionPrecheckCache();
          state.bundleRootPath = "/bundle-b";
          state.bundleGeneration = 1;
          state.fieldValues = { bam_path: "/b/fresh.bam" };
          guard.finish(true);
        },
      },
      check(outcomes) {
        assertAllFulfilled(outcomes);
        assert.equal(state.bundleRootPath, "/bundle-b");
        assert.equal(state.dataSourcePayloads.has("control:bam_path"), false, "stale bundle A datasource must not populate bundle B");
        assert.equal(state.actionPrechecks.has("precheck:a"), false, "stale bundle A precheck must not populate bundle B");
        assert.equal(state.fieldValues.bam_path, "/b/fresh.bam", "stale datasource default option must not overwrite bundle B field");
      },
    };
  });
  assert.ok(schedules >= 6, `expected >= 6 schedules, got ${schedules}`);
});
