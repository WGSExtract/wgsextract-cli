import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { EventEmitter } from "node:events";
import { existsSync, readFileSync } from "node:fs";
import { chromium, webkit } from "playwright";
import { describePreviewForUrl } from "./preview.mjs";
import { installSharedTsResolver } from "./resolve-shared-ts.mjs";

installSharedTsResolver();

/** Derives the default 6-char base36 URL suffix for a test fixture person or file ID. */
export function slugFor(id) {
  return BigInt(`0x${createHash("sha256").update(id).digest("hex")}`)
    .toString(36)
    .padStart(50, "0")
    .slice(0, 6);
}

let engine = chromium;
const sharedBrowsers = new Map();

export function useWebKit() {
  engine = webkit;
}

export async function pressTab(page, { backward = false } = {}) {
  // macOS WebKit requires Option to include buttons and links in native focus traversal.
  const macWebKit = process.platform === "darwin" && page.context().browser()?.browserType().name() === "webkit";
  await page.keyboard.press(`${macWebKit ? "Alt+" : ""}${backward ? "Shift+" : ""}Tab`);
}

async function closeSharedBrowsers() {
  const launches = [...sharedBrowsers.values()];
  sharedBrowsers.clear();
  await Promise.all(
    launches.map(async (launchPromise) => {
      const browser = await launchPromise.catch(() => null);
      await browser?.close().catch(() => undefined);
    })
  );
}

const canPoolInProcess = Boolean(process.env.NODE_TEST_CONTEXT && process.argv[1]);

if (canPoolInProcess) {
  const { after } = await import("node:test");
  after(closeSharedBrowsers);
}

// Wait across animation frames until every locator reports identical non-empty geometry twice in a row.
async function settledMetrics(page, locators) {
  const handles = await Promise.all(locators.map((locator) => locator.elementHandle()));
  let state;
  try {
    state = await page.evaluateHandle((elements) => ({ elements, previous: null, frames: 0 }), handles);
    const settled = await page.waitForFunction(
      (tracker) => {
        // Skip the initial synchronous poll so ResizeObserver and MediaQuery updates apply first.
        if (tracker.frames++ === 0) return false;
        const metrics = tracker.elements.map((element) => {
          if (!element?.isConnected) return null;
          const { x, y, width, height } = element.getBoundingClientRect();
          return width > 0 && height > 0
            ? {
                x,
                y,
                width,
                height,
                scrollWidth: element.scrollWidth,
                clientWidth: element.clientWidth,
                scrollHeight: element.scrollHeight,
                clientHeight: element.clientHeight,
              }
            : null;
        });
        if (metrics.some((metric) => metric === null)) {
          tracker.previous = null;
          return false;
        }
        const same =
          tracker.previous !== null &&
          metrics.every((metric, index) => {
            const prior = tracker.previous[index];
            return Object.keys(metric).every((key) => metric[key] === prior[key]);
          });
        tracker.previous = metrics;
        return same ? metrics : false;
      },
      state,
      { polling: "raf" }
    );
    try {
      return await settled.jsonValue();
    } finally {
      await settled.dispose();
    }
  } finally {
    await state?.dispose();
    await Promise.all(handles.map((handle) => handle?.dispose()));
  }
}

// Wait across animation frames until main's layout geometry and scroll extents settle.
export async function waitForLayoutSettled(page) {
  const [main] = await settledMetrics(page, [page.getByRole("main")]);
  return main;
}

export async function assertMainFits(page) {
  const { scrollWidth, clientWidth } = await waitForLayoutSettled(page);
  assert.ok(scrollWidth <= clientWidth, `Main scrolls horizontally: ${scrollWidth}px of content in ${clientWidth}px`);
}

// Wait across animation frames until every locator reports identical non-empty geometry twice in a row.
export async function settledBoundingBoxes(page, locators) {
  const metrics = await settledMetrics(page, locators);
  return metrics.map(({ x, y, width, height }) => ({ x, y, width, height }));
}

function isConnectionRefused(error) {
  const message = error instanceof Error ? error.message : String(error);
  return /ERR_CONNECTION_REFUSED|ECONNREFUSED|Connection refused|Could not connect to the server/i.test(message);
}

const instrumentedPages = new WeakSet();

/** Attach preview exit/stderr diagnostics when a page navigation fails with ERR_CONNECTION_REFUSED (#2344). */
export function instrumentPage(page, describePreview = describePreviewForUrl) {
  if (instrumentedPages.has(page)) return page;
  instrumentedPages.add(page);
  const wrapNavigation = (method, targetFor) => {
    const original = page[method].bind(page);
    page[method] = async (...args) => {
      try {
        return await original(...args);
      } catch (error) {
        if (isConnectionRefused(error)) {
          const diagnostics = await describePreview(targetFor(...args));
          if (diagnostics) {
            console.error(diagnostics);
            if (error instanceof Error) error.message = `${error.message}\n${diagnostics}`;
          }
        }
        throw error;
      }
    };
  };
  wrapNavigation("goto", (url) => url);
  wrapNavigation("reload", () => page.url());
  return page;
}

const clinicalPolicy = JSON.parse(
  readFileSync(new URL("../../../policy/defaults/clinical.json", import.meta.url), "utf8")
);

/** The localStorage key the New UI keeps the one-time health task acknowledgement in (#2301). */
export const HEALTH_ACKNOWLEDGED_KEY = clinicalPolicy.health_gate.storage_key;
/** The current HealthGate consent_version from policy/defaults/clinical.json. */
export const HEALTH_CONSENT_VERSION = String(clinicalPolicy.health_gate.consent_version);

function launchEngineBrowser(targetEngine) {
  const systemChromium = "/usr/bin/chromium";
  const executablePath =
    targetEngine === chromium && !existsSync(chromium.executablePath()) && existsSync(systemChromium)
      ? systemChromium
      : undefined;
  return targetEngine.launch({ executablePath });
}

async function acquireSharedBrowser(targetEngine) {
  while (true) {
    const existing = sharedBrowsers.get(targetEngine);
    if (existing) {
      const browser = await existing.catch(() => null);
      if (browser?.isConnected()) return browser;
      if (sharedBrowsers.get(targetEngine) !== existing) continue;
      sharedBrowsers.delete(targetEngine);
    }
    const launching = launchEngineBrowser(targetEngine).catch((error) => {
      if (sharedBrowsers.get(targetEngine) === launching) sharedBrowsers.delete(targetEngine);
      throw error;
    });
    sharedBrowsers.set(targetEngine, launching);
    return launching;
  }
}

export function createScopedBrowserHandle(t, shared, prepare = async (page) => page) {
  const ownedContexts = new Set();
  const pendingCreations = new Set();
  const registeredListeners = [];
  const contextEvents = new EventEmitter();
  let closed = false;
  let closePromise = null;
  const assertOpen = () => {
    if (closed) throw new Error("Browser has been closed");
  };
  const trackContext = (context) => {
    ownedContexts.add(context);
    context.once("close", () => ownedContexts.delete(context));
    return context;
  };
  const createTracked = (factory) => {
    if (closed) return Promise.reject(new Error("Browser has been closed"));
    const pending = (async () => {
      const { context, result } = await factory();
      if (closed) {
        await context.close().catch(() => undefined);
        throw new Error("Browser has been closed");
      }
      trackContext(context);
      contextEvents.emit("context", context);
      return result;
    })();
    const settled = pending.catch(() => undefined);
    pendingCreations.add(settled);
    void settled.finally(() => pendingCreations.delete(settled));
    return pending;
  };
  const removeTrackedListener = (event, listener) => {
    if (event === "context") {
      contextEvents.off("context", listener);
      return;
    }
    for (let index = registeredListeners.length - 1; index >= 0; index--) {
      const entry = registeredListeners[index];
      if (entry.event === event && (entry.listener === listener || entry.wrapped === listener)) {
        registeredListeners.splice(index, 1);
        shared.off(event, entry.wrapped);
      }
    }
  };
  const closeOwned = () => {
    if (!closePromise) {
      closed = true;
      contextEvents.removeAllListeners();
      for (const entry of registeredListeners.splice(0)) {
        shared.off(entry.event, entry.wrapped);
      }
      closePromise = (async () => {
        while (pendingCreations.size > 0) {
          await Promise.all([...pendingCreations]);
        }
        const contexts = [...ownedContexts];
        ownedContexts.clear();
        await Promise.all(contexts.map((context) => context.close().catch(() => undefined)));
      })();
    }
    return closePromise;
  };
  t.after(closeOwned);

  const proxy = new globalThis.Proxy(shared, {
    get(target, property, receiver) {
      if (property === "isConnected") {
        return () => !closed && target.isConnected();
      }
      if (property === "newPage") {
        return (...args) => {
          if (closed) return Promise.reject(new Error("Browser has been closed"));
          const pending = (async () => {
            const context = await proxy.newContext(...args);
            try {
              const page = await context.newPage();
              if (closed) {
                await context.close().catch(() => undefined);
                throw new Error("Browser has been closed");
              }
              const originalClose = page.close?.bind(page);
              if (originalClose) {
                page.close = async (...closeArgs) => {
                  try {
                    await originalClose(...closeArgs);
                  } finally {
                    await context.close().catch(() => undefined);
                  }
                };
              }
              return page;
            } catch (error) {
              await context.close().catch(() => undefined);
              throw error;
            }
          })();
          const settled = pending.catch(() => undefined);
          pendingCreations.add(settled);
          void settled.finally(() => pendingCreations.delete(settled));
          return pending;
        };
      }
      if (property === "newContext") {
        return (...args) =>
          createTracked(async () => {
            const context = await target.newContext(...args);
            const originalContextNewPage = context.newPage.bind(context);
            context.newPage = async (...pageArgs) => prepare(await originalContextNewPage(...pageArgs));
            return { context, result: context };
          });
      }
      if (property === "close") {
        return closeOwned;
      }
      if (property === "contexts") {
        return () => (closed ? [] : [...ownedContexts]);
      }
      if (property === "on" || property === "addListener" || property === "prependListener") {
        return (event, listener) => {
          assertOpen();
          if (event === "context") {
            contextEvents[property]("context", listener);
            return proxy;
          }
          registeredListeners.push({ event, listener, wrapped: listener });
          target[property](event, listener);
          return proxy;
        };
      }
      if (property === "once" || property === "prependOnceListener") {
        return (event, listener) => {
          assertOpen();
          if (event === "context") {
            contextEvents[property]("context", listener);
            return proxy;
          }
          const entry = { event, listener, wrapped: null };
          entry.wrapped = (...args) => {
            const index = registeredListeners.indexOf(entry);
            if (index >= 0) registeredListeners.splice(index, 1);
            return listener(...args);
          };
          registeredListeners.push(entry);
          target[property](event, entry.wrapped);
          return proxy;
        };
      }
      if (property === "off" || property === "removeListener") {
        return (event, listener) => {
          removeTrackedListener(event, listener);
          return proxy;
        };
      }
      if (property === "removeAllListeners") {
        return (event) => {
          if (event === undefined || event === "context") contextEvents.removeAllListeners("context");
          for (let index = registeredListeners.length - 1; index >= 0; index--) {
            const entry = registeredListeners[index];
            if (event === undefined || entry.event === event) {
              registeredListeners.splice(index, 1);
              shared.off(entry.event, entry.wrapped);
            }
          }
          return proxy;
        };
      }
      const value = globalThis.Reflect.get(target, property, receiver);
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
  return proxy;
}

/**
 * Pages start with the health task acknowledgement given, so suites that open
 * health tasks test those pages; pass `acknowledgeHealthTasks: false` to test the acknowledgement.
 */
export async function launchBrowser(t, { acknowledgeHealthTasks = true } = {}) {
  const prepare = async (page) => {
    if (acknowledgeHealthTasks)
      await page.addInitScript(
        ([key, version]) => globalThis.localStorage.setItem(key, version),
        [HEALTH_ACKNOWLEDGED_KEY, HEALTH_CONSENT_VERSION]
      );
    return instrumentPage(page);
  };

  const canReuse = canPoolInProcess && typeof t?.test === "function";
  if (!canReuse) {
    const browser = await launchEngineBrowser(engine);
    const originalNewPage = browser.newPage.bind(browser);
    browser.newPage = async (...args) => prepare(await originalNewPage(...args));
    const originalNewContext = browser.newContext.bind(browser);
    browser.newContext = async (...args) => {
      const context = await originalNewContext(...args);
      const originalContextNewPage = context.newPage.bind(context);
      context.newPage = async (...pageArgs) => prepare(await originalContextNewPage(...pageArgs));
      return context;
    };
    t.after(() => browser.close());
    return browser;
  }

  const shared = await acquireSharedBrowser(engine);
  return createScopedBrowserHandle(t, shared, prepare);
}
