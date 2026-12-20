import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

for (const width of [1512, 390]) {
  test(`#2887: top bar scrolls with page content at ${width}px and keyboard search still opens`, async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width, height: 700 }, colorScheme: "dark" });
    const personId = "annotation-person";
    await page.route("**/v1/library?*", (route) =>
      route.fulfill({
        json: {
          version: "1",
          people: [{ id: personId, name: "Annotation Person", files: [] }],
          unassigned: [],
        },
      })
    );
    for (const path of [`people/${slugFor(personId)}`, "tasks", "learn/sequencing"]) {
      await page.goto(`${url}/next/${path}`);
      await page.locator("h1").waitFor();
      const banner = page.getByRole("banner");
      await banner.waitFor();
      const movement = await page.getByRole("main").evaluate((main) => {
        // Short routes still share the same scroll contract as long person pages.
        const spacer = document.createElement("div");
        spacer.style.height = "1000px";
        main.append(spacer);
        main.scrollTop = 0;
        const top = main.querySelector("header.top");
        const before = top.getBoundingClientRect().top;
        main.scrollTop = 250;
        return { moved: before - top.getBoundingClientRect().top, bottom: top.getBoundingClientRect().bottom };
      });
      assert.equal(Math.round(movement.moved), 250);
      assert.ok(movement.bottom < 0);
      await assertMainFits(page);
      await page.keyboard.press("Meta+k");
      await page.getByRole("dialog").waitFor();
      await page.keyboard.press("Escape");
      await page.getByRole("dialog").waitFor({ state: "hidden" });
    }
  });
}
