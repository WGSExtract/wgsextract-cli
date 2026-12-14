import assert from "node:assert/strict";
import { createHash } from "node:crypto";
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

export function useWebKit() {
  engine = webkit;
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

/**
 * Pages start with the health task acknowledgement given, so suites that open
 * health tasks test those pages; pass `acknowledgeHealthTasks: false` to test the acknowledgement.
 */
export async function launchBrowser(t, { acknowledgeHealthTasks = true } = {}) {
  const systemChromium = "/usr/bin/chromium";
  const executablePath =
    engine === chromium && !existsSync(chromium.executablePath()) && existsSync(systemChromium)
      ? systemChromium
      : undefined;
  const browser = await engine.launch({ executablePath });
  const prepare = async (page) => {
    if (acknowledgeHealthTasks)
      await page.addInitScript(
        ([key, version]) => globalThis.localStorage.setItem(key, version),
        [HEALTH_ACKNOWLEDGED_KEY, HEALTH_CONSENT_VERSION]
      );
    return instrumentPage(page);
  };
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
