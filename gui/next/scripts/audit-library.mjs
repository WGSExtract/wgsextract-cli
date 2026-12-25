import { execFileSync } from "node:child_process";
import { performance } from "node:perf_hooks";

export async function painted(page) {
  await page.evaluate(
    () => new Promise((resolve) => globalThis.requestAnimationFrame(() => globalThis.requestAnimationFrame(resolve)))
  );
}

async function memory(browser, cdp) {
  const { metrics } = await cdp.send("Performance.getMetrics");
  const heap = metrics.find(({ name }) => name === "JSHeapUsedSize")?.value ?? 0;
  const session = await browser.newBrowserCDPSession();
  try {
    const { processInfo } = await session.send("SystemInfo.getProcessInfo");
    const rss = (ids) =>
      ids.length && process.platform !== "win32"
        ? execFileSync("ps", ["-o", "rss=", "-p", ids.join(",")], { encoding: "utf8" })
            .trim()
            .split(/\s+/)
            .reduce((sum, value) => sum + Number(value), 0) / 1024
        : null;
    return {
      jsHeapMiB: heap / 1048576,
      rendererRssMiB: rss(processInfo.filter(({ type }) => type === "renderer").map(({ id }) => id)),
      browserProcessRssMiB: rss(processInfo.map(({ id }) => id)),
    };
  } finally {
    await session.detach();
  }
}

/** Opt-in large-library qualification: actual all-file rows, filter typing and browser memory. */
export async function auditLibrary(browser, page, cdp, firstDataRenderMs) {
  const peopleMemory = await memory(browser, cdp);
  const start = performance.now();
  await page.getByText("All files", { exact: true }).click();
  await page.locator("tr.genome-row").first().waitFor();
  await painted(page);
  const allFilesRenderMs = performance.now() - start;
  const rows = await page.locator("tr.genome-row").count();
  const allFilesMemory = await memory(browser, cdp);
  const input = page.getByRole("searchbox", { name: "Filter people or files", exact: true });
  const typing = [];
  for (const key of "sample-00000") {
    const start = performance.now();
    await input.pressSequentially(key);
    await painted(page);
    typing.push({ key, ms: performance.now() - start, rows: await page.locator("tr.genome-row").count() });
  }
  const filteredMemory = await memory(browser, cdp);
  await input.fill("");
  await painted(page);
  const restoredRows = await page.locator("tr.genome-row").count();
  if (restoredRows !== rows) throw new Error(`Filter lost rows: ${restoredRows} instead of ${rows}`);
  return {
    firstDataRenderMs,
    allFilesRenderMs,
    rows,
    restoredRows,
    peopleMemory,
    allFilesMemory,
    filteredMemory,
    typing,
  };
}
