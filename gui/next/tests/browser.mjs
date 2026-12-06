import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { chromium, webkit } from "playwright";

let engine = chromium;

export function useWebKit() {
  engine = webkit;
}

export async function assertMainFits(page) {
  const { scrollWidth, clientWidth } = await page.getByRole("main").evaluate((main) => ({
    scrollWidth: main.scrollWidth,
    clientWidth: main.clientWidth,
  }));
  assert.ok(scrollWidth <= clientWidth, `Main scrolls horizontally: ${scrollWidth}px of content in ${clientWidth}px`);
}

// Wait across animation frames until every locator reports identical non-empty geometry twice in a row.
export async function settledBoundingBoxes(page, locators) {
  const handles = await Promise.all(locators.map((locator) => locator.elementHandle()));
  let state;
  try {
    state = await page.evaluateHandle((elements) => ({ elements, previous: null, frames: 0 }), handles);
    const settled = await page.waitForFunction(
      (tracker) => {
        // Skip the initial synchronous poll so ResizeObserver and MediaQuery updates apply first.
        if (tracker.frames++ === 0) return false;
        const boxes = tracker.elements.map((element) => {
          if (!element?.isConnected) return null;
          const { x, y, width, height } = element.getBoundingClientRect();
          return width > 0 && height > 0 ? { x, y, width, height } : null;
        });
        if (boxes.some((box) => box === null)) {
          tracker.previous = null;
          return false;
        }
        const same =
          tracker.previous !== null &&
          boxes.every((box, index) => {
            const prior = tracker.previous[index];
            return box.x === prior.x && box.y === prior.y && box.width === prior.width && box.height === prior.height;
          });
        tracker.previous = boxes;
        return same ? boxes : false;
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

export async function launchBrowser(t) {
  const systemChromium = "/usr/bin/chromium";
  const executablePath =
    engine === chromium && !existsSync(chromium.executablePath()) && existsSync(systemChromium)
      ? systemChromium
      : undefined;
  const browser = await engine.launch({ executablePath });
  t.after(() => browser.close());
  return browser;
}
