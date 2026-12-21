import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { assertMainFits, launchBrowser, settledBoundingBoxes } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/anneb4/", import.meta.url));

test(
  "guided explanations use keyboard accessible help popovers in both themes and narrow layouts",
  { timeout: 90_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    await page.goto(`${url}/next/task/microarray`);
    const help = page.getByRole("button", { name: "What are microarray files for?", exact: true });
    await help.waitFor();
    assert.equal(await help.innerText(), "What are microarray files for?");
    const notice = page.locator("p.guided-note").filter({ hasText: "Uploading shares" });
    const noticeText = "Uploading shares the person’s genotypes with that company: read its privacy terms first.";
    assert.equal(await notice.innerText(), noticeText);
    assert.equal(await notice.isVisible(), true);
    assert.equal(await notice.locator("xpath=ancestor::*[@popover or self::details or @role='tooltip']").count(), 0);
    assert.equal(
      await page.getByRole("dialog", { name: "What are microarray files for?", exact: true }).isVisible(),
      false
    );
    await mkdir(output, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.evaluate((theme) => (document.documentElement.dataset.theme = theme), theme);
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
        await notice.waitFor({ state: "visible" });
        assert.equal(await notice.isVisible(), true);
        if (width === 390) {
          const [target] = await settledBoundingBoxes(page, [help]);
          assert.ok(target.width >= 44 && target.height >= 44, `Help target is ${target.width}×${target.height}`);
        }
        await page.screenshot({ path: `${output}/guided-help-${theme}-${width}.png`, animations: "disabled" });
        await help.focus();
        await page.keyboard.press("Enter");
        const dialog = page.getByRole("dialog", { name: "What are microarray files for?", exact: true });
        await dialog.waitFor();
        await page.waitForFunction(
          () => document.querySelector(".help-trigger").getAttribute("aria-expanded") === "true"
        );
        assert.equal(await help.getAttribute("aria-controls"), await dialog.getAttribute("id"));
        assert.ok((await dialog.innerText()).includes("23andMe"));
        const bounds = await dialog.boundingBox();
        assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= width);
        await assertMainFits(page);
        await page.screenshot({ path: `${output}/guided-explanation-${theme}-${width}.png`, animations: "disabled" });
        await page.keyboard.press("Escape");
        await dialog.waitFor({ state: "hidden" });
        await page.waitForFunction(
          () => document.querySelector(".help-trigger").getAttribute("aria-expanded") === "false"
        );
        assert.equal(await help.evaluate((button) => button === document.activeElement), true);
      }
    }
    const touchContext = await browser.newContext({ hasTouch: true, viewport: { width: 1280, height: 900 } });
    t.after(() => touchContext.close());
    const touchPage = await touchContext.newPage();
    await touchPage.goto(`${url}/next/task/microarray`);
    const touchHelp = touchPage.getByRole("button", { name: "What are microarray files for?", exact: true });
    await touchHelp.waitFor();
    assert.equal(await touchPage.evaluate(() => globalThis.matchMedia("(pointer: coarse)").matches), true);
    const touchTarget = await touchHelp.boundingBox();
    assert.ok(
      touchTarget.width >= 44 && touchTarget.height >= 44,
      `Coarse help target is ${touchTarget.width}×${touchTarget.height}`
    );
    await page.goto(`${url}/next/task/convert`);
    await page.getByRole("textbox", { name: "From", exact: true }).fill("/data/source.bam");
    const convertHelp = page.getByRole("button", { name: "What changes when you convert?", exact: true });
    assert.equal(await convertHelp.innerText(), "What changes when you convert?");
    await convertHelp.click();
    await page.getByRole("dialog", { name: "What changes when you convert?", exact: true }).waitFor();
    await page.keyboard.press("Escape");

    await page.goto(`${url}/next/task/cfasta`);
    const relatedHelp = page.getByRole("button", { name: "Related tools", exact: true });
    assert.equal(await relatedHelp.innerText(), "Related tools");
    for (const theme of ["light", "dark"]) {
      await page.evaluate((theme) => (document.documentElement.dataset.theme = theme), theme);
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
        await relatedHelp.scrollIntoViewIfNeeded();
        await assertMainFits(page);
        await page.screenshot({ path: `${output}/guided-related-tools-${theme}-${width}.png`, animations: "disabled" });
      }
    }
    await relatedHelp.focus();
    await page.keyboard.press("Space");
    const related = page.getByRole("dialog", { name: "Related tools", exact: true });
    await related.waitFor();
    await page.keyboard.press("Tab");
    assert.equal(
      await related
        .getByRole("link")
        .first()
        .evaluate((link) => link === document.activeElement),
      true
    );
    await page.keyboard.press("Escape");
    await related.waitFor({ state: "hidden" });
    assert.equal(await relatedHelp.evaluate((button) => button === document.activeElement), true);
    await relatedHelp.click();
    await related.waitFor();
    const destination = await related.getByRole("link").first().getAttribute("href");
    assert.notEqual(new URL(destination, url).href, page.url());
    await related.getByRole("link").first().click();
    await page.waitForURL(new URL(destination, url).href);
    assert.equal(await page.getByRole("dialog", { name: "Related tools", exact: true }).count(), 0);
  }
);
