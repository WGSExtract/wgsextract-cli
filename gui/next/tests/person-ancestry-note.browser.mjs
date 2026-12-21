import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { mkdir } from "node:fs/promises";
import { startPreview } from "./preview.mjs";
import { launchBrowser, slugFor } from "./browser.mjs";

test(
  "#2907: ancestry summary disclaimer is an accessible info tooltip with unchanged wording",
  { timeout: 120_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    t.after(() => context.close());
    const page = await context.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "ancestry-test";
    });
    const file = {
      id: "ancestry-file",
      name: "byron.cram",
      kind: "CRAM",
      location: "/fixture/byron.cram",
      size_bytes: 4096,
      status: "ready",
      build: "GRCh38",
    };
    const job = {
      id: "ancestry-result",
      op: "ancestry/admixture",
      status: "succeeded",
      created: "2026-12-06T10:00:00Z",
      finished: "2026-12-06T10:01:00Z",
      inputs: { paths: [file.location] },
      result: { metrics: { ancestry_k7_european: 0.6, ancestry_k7_middle_eastern: 0.4 } },
    };
    await page.route("**/v1/library*", (route) =>
      route.fulfill({
        json: { people: [{ id: "ancestry-person", name: "Byron", files: [file] }], unassigned: [], unlisted: [] },
      })
    );
    for (const prefix of ["v1", "api/next"]) {
      await page.route(`**/${prefix}/jobs?*`, (route) => route.fulfill({ json: { jobs: [job], complete: true } }));
      await page.route(`**/${prefix}/jobs/${job.id}*`, (route) => route.fulfill({ json: job }));
    }
    await page.goto(`${url}/next/people/${slugFor("ancestry-person")}`);
    const card = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
    const info = card.getByRole("button", { name: "Ancestral Roots (an Admixture calculator)", exact: true });
    await info.waitFor();
    assert.equal(await card.locator(".ancestry-body details.summary-details").count(), 0);
    const note = "Not an ethnicity. These are shares of reference populations. From byron.cram.";
    assert.equal(await card.getByText("Not an ethnicity.", { exact: true }).count(), 0);
    const output = fileURLToPath(new URL("../../../out/2907c/", import.meta.url));
    await mkdir(output, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.evaluate((theme) => (document.documentElement.dataset.theme = theme), theme);
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
        const target = await info.boundingBox();
        assert.ok(
          target.width >= 44 && target.height >= 44,
          `Ancestry info target is ${target.width}×${target.height}`
        );
        await card.screenshot({ path: `${output}/ancestry-after-${theme}-${width}.png`, animations: "disabled" });
        await info.focus();
        const tooltip = page.getByRole("tooltip");
        await tooltip.waitFor();
        assert.equal((await tooltip.innerText()).replace(/\s+/g, " ").trim(), note);
        assert.equal(await tooltip.locator("strong").innerText(), "Not an ethnicity.");
        assert.equal(await info.getAttribute("aria-describedby"), await tooltip.getAttribute("id"));
        assert.equal(await info.getAttribute("aria-expanded"), "true");
        const bounds = await tooltip.boundingBox();
        assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= width);
        assert.ok(bounds.y >= 0 && bounds.y + bounds.height <= 900);
        await page.screenshot({ path: `${output}/ancestry-tooltip-${theme}-${width}.png`, animations: "disabled" });
        await page.keyboard.press("Escape");
        await tooltip.waitFor({ state: "hidden" });
        assert.equal(await info.evaluate((button) => button === document.activeElement), true);
        await info.press("Enter");
        await tooltip.waitFor();
        await info.press("Space");
        await tooltip.waitFor({ state: "hidden" });
        await info.evaluate((button) => button.blur());
        // #2907 ann-9aeca16a retains the #2736 hover and outside-click contract.
        await info.hover();
        await tooltip.waitFor();
        await page.mouse.move(10, 10);
        await tooltip.waitFor({ state: "hidden" });
        await info.click();
        await tooltip.waitFor();
        await page.getByRole("heading", { name: "Byron", exact: true }).click(); // locator-guard: dynamic — fixture person name
        await tooltip.waitFor({ state: "hidden" });
      }
    }
    const touchContext = await browser.newContext({ hasTouch: true, viewport: { width: 390, height: 900 } });
    t.after(() => touchContext.close());
    const touchPage = await touchContext.newPage();
    await touchPage.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "ancestry-test";
    });
    await touchPage.route("**/v1/library*", (route) =>
      route.fulfill({
        json: { people: [{ id: "ancestry-person", name: "Byron", files: [file] }], unassigned: [], unlisted: [] },
      })
    );
    for (const prefix of ["v1", "api/next"]) {
      await touchPage.route(`**/${prefix}/jobs?*`, (route) => route.fulfill({ json: { jobs: [job], complete: true } }));
      await touchPage.route(`**/${prefix}/jobs/${job.id}*`, (route) => route.fulfill({ json: job }));
    }
    await touchPage.goto(`${url}/next/people/${slugFor("ancestry-person")}`);
    const touchInfo = touchPage.getByRole("button", { name: "Ancestral Roots (an Admixture calculator)", exact: true });
    await touchInfo.tap();
    const touchTooltip = touchPage.getByRole("tooltip");
    await touchTooltip.waitFor();
    assert.equal((await touchTooltip.innerText()).replace(/\s+/g, " ").trim(), note);
    await touchInfo.tap();
    await touchTooltip.waitFor({ state: "hidden" });
    await touchInfo.tap();
    await touchTooltip.waitFor();
    await touchPage.getByRole("heading", { name: "Byron", exact: true }).tap(); // locator-guard: dynamic — fixture person name
    await touchTooltip.waitFor({ state: "hidden" });
  }
);
