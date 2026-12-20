import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/batch-tasks/", import.meta.url));

test("#2890: Library has no batch panel; Tasks keeps selection and old links", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  await mkdir(output, { recursive: true });
  const page = await browser.newPage();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  const people = ["Alex Moreno", "Gordon McDonald", "Helen McDonald", "Reginald McDonald"].map((name, index) => ({
    id: `person-${index}`,
    name,
    files: [
      {
        id: `file-${index}`,
        name: `${name.split(" ")[0].toLowerCase()}.bam`,
        kind: "BAM",
        location: `/fixture/person-${index}.bam`,
        status: "ready",
        readiness: { index: "present" },
        size_bytes: 42_000_000_000,
        build: "GRCh38",
      },
    ],
  }));
  await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
    route.fulfill({ json: { version: "fixture", people, unassigned: [] } })
  );
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`${url}/next/`);
    await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
    await page.getByRole("table").first().waitFor();
    assert.equal(await page.locator("section.batch-analysis").count(), 0);
    assert.equal(await page.getByRole("button", { name: "Run for several people…", exact: true }).count(), 0);
    const toolbar = page.locator(".library-toolbar");
    const storage = page.getByRole("region", { name: "Storage by file type", exact: true });
    assert.equal(
      await toolbar.evaluate((element) =>
        Boolean(
          element.compareDocumentPosition(document.querySelector("section.storage-breakdown")) &
          globalThis.Node.DOCUMENT_POSITION_FOLLOWING
        )
      ),
      true,
      "The Library toolbar must precede storage in reading order"
    );
    const toolbarBox = await toolbar.boundingBox();
    const storageBox = await storage.boundingBox();
    assert.ok(
      toolbarBox && storageBox && storageBox.y >= toolbarBox.y + toolbarBox.height,
      "Storage must sit below the complete toolbar, including wrapped controls"
    );
    await assertMainFits(page);
    await page.screenshot({ path: `${output}/library-${width}.png`, animations: "disabled" });
    await page.goto(`${url}/next/tasks`);
    await page.getByRole("button", { name: "Run for several people…", exact: true }).click();
    await page.getByLabel("Analysis", { exact: true }).selectOption("qc/coverage");
    const region = page.getByRole("region", { name: "Batch analysis", exact: true });
    const checkboxes = region.getByRole("checkbox");
    const enabled = checkboxes.and(page.locator(":enabled")).first();
    await enabled.check();
    assert.equal(await enabled.isChecked(), true);
    assert.equal(await region.getByRole("button", { name: "Review batch", exact: true }).isEnabled(), true);
    await assertMainFits(page);
    await page.screenshot({ path: `${output}/tasks-batch-${width}.png`, animations: "disabled" });
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  for (const hash of ["batch-analysis", "library-batch-operation"]) {
    await page.goto(`${url}/next/#${hash}`);
    await page.waitForURL(`${url}/next/tasks?batch=1`);
    await page.getByLabel("Analysis", { exact: true }).waitFor();
    assert.equal(await page.locator(".batch-analysis-panel").count(), 1);

    // Tasks-to-Tasks navigation reuses the picker; Back must reopen the legacy request.
    await page.locator("nav.sidebar").getByRole("link", { name: "Tasks", exact: true }).click();
    await page.waitForURL(`${url}/next/tasks`);
    await page
      .getByRole("region", { name: "Batch analysis", exact: true })
      .getByRole("button", { name: "Close", exact: true })
      .click();
    await page.getByRole("button", { name: "Run for several people…", exact: true }).waitFor();
    await page.goBack();
    await page.waitForURL(`${url}/next/tasks?batch=1`);
    await page.getByLabel("Analysis", { exact: true }).waitFor();
    assert.equal(await page.locator(".batch-analysis-panel").count(), 1);
  }

  // Closing leaves tasks?batch=1 in the URL; every later legacy-link request must still reopen the picker.
  for (const request of ["first", "second"]) {
    await page
      .getByRole("region", { name: "Batch analysis", exact: true })
      .getByRole("button", { name: "Close", exact: true })
      .click();
    await page.getByRole("button", { name: "Run for several people…", exact: true }).waitFor();
    await page.evaluate(() => {
      const link = document.createElement("a");
      link.href = "/next/#batch-analysis";
      document.body.append(link);
      link.click();
      link.remove();
    });
    await page.waitForURL(`${url}/next/tasks?batch=1`);
    await page.getByLabel("Analysis", { exact: true }).waitFor();
    assert.equal(await page.locator(".batch-analysis-panel").count(), 1, `${request} legacy link after a close`);
  }
});

test("#2890: Tasks does not offer batch analysis in an editable empty Library", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
    route.fulfill({ json: { version: "fixture", people: [], unassigned: [] } })
  );
  await page.goto(`${url}/next/`);
  await page.getByRole("button", { name: "New person", exact: true }).waitFor();
  for (const query of ["", "?batch=1"]) {
    await page.locator("nav.sidebar").getByRole("link", { name: "Tasks", exact: true }).click();
    await page.waitForURL(`${url}/next/tasks`);
    if (query) await page.goto(`${url}/next/tasks${query}`);
    await page.getByRole("heading", { name: "Tasks", exact: true }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Run for several people…", exact: true }).count(), 0);
    assert.equal(await page.getByRole("region", { name: "Batch analysis", exact: true }).count(), 0);
  }
});
