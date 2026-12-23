import assert from "node:assert/strict";
import test from "node:test";
import { auditLibrary } from "../scripts/audit-library.mjs";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("library performance audit measures actual file rows and restores them after typing", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 874 } });
  await page.route("**/v1/library*", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "synthetic",
            name: "Synthetic Person",
            files: Array.from({ length: 20 }, (_, i) => ({
              id: `file-${i}`,
              name: `sample-${String(i).padStart(5, "0")}.fastq`,
              kind: "FASTQ",
              status: "ready",
              size_bytes: 20,
            })),
          },
        ],
        unassigned: [],
        unlisted: [],
        version: "fixture",
        truncated: false,
      },
    })
  );
  await page.goto(`${url}/next/`);
  await page.getByRole("table", { name: "Library", exact: true }).waitFor();
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Performance.enable");
  const result = await auditLibrary(browser, page, cdp, 1);
  assert.equal(result.firstDataRenderMs, 1);
  assert.equal(result.rows, 20);
  assert.equal(result.restoredRows, 20);
  assert.equal(result.typing.length, "sample-00000".length);
  assert.equal(result.typing.at(-1).rows, 1);
  assert.ok(result.allFilesRenderMs > 0);
  assert.ok(result.allFilesMemory.jsHeapMiB > 0);
  await cdp.detach();
});
