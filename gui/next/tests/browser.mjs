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
