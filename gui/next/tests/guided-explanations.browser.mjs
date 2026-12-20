import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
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
    assert.equal(await page.locator("details.guided-more").count(), 0);
    await mkdir(output, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.evaluate((theme) => (document.documentElement.dataset.theme = theme), theme);
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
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
    await page.goto(`${url}/next/task/convert`);
    await page.getByRole("textbox", { name: "From", exact: true }).fill("/data/source.bam");
    const convertHelp = page.getByRole("button", { name: "What changes when you convert?", exact: true });
    await convertHelp.click();
    await page.getByRole("dialog", { name: "What changes when you convert?", exact: true }).waitFor();
    await page.keyboard.press("Escape");

    await page.goto(`${url}/next/task/dfasta`);
    const relatedHelp = page.getByRole("button", { name: "Related tools", exact: true });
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
    await related.getByRole("link").first().click();
    await page.waitForURL(/\/next\/task\//);
    assert.equal(await page.getByRole("dialog", { name: "Related tools", exact: true }).count(), 0);
  }
);
