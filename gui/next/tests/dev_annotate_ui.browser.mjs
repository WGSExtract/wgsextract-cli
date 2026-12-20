import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
const script = readFileSync(new URL("../../../scripts/dev_annotate_ui.js", import.meta.url), "utf8");

for (const promotedBar of [false, true]) {
  test(
    `dev_annotate_ui picks modal children and isolates controls and Escape (promoted bar: ${promotedBar})`,
    { timeout: 30000 },
    async (t) => {
      const browser = await launchBrowser(t);
      try {
        const page = await browser.newPage({
          viewport: { width: 1000, height: 800 },
        });
        await page.route("**/__dev/annotations", (route) => route.fulfill({ json: { items: [], target: null } }));
        await page.route("http://annotate.test/", (route) => route.fulfill({ body: "<!doctype html>" }));
        await page.goto("http://annotate.test/");
        await page.setContent(`
      <style>dialog { width: 400px; } [data-testid="dev-build-bar"] { position: fixed; bottom: 0; }</style>
      <button id="underneath">Underlying action</button>
      <div data-testid="dev-build-bar"><span class="dev-build-bar-right">build</span></div>
      <dialog id="modal"><h2>Review fix</h2><button id="inner">Inner action</button></dialog>
      <dialog id="nested"><h2>Nested modal</h2><button id="nested-inner">Nested action</button></dialog>
    `);
        await page.evaluate((promotedBar) => {
          globalThis.appClicks = 0;
          globalThis.appKeys = 0;
          document.addEventListener(
            "pointerdown",
            (event) => {
              const modal = document.querySelector("dialog:modal");
              if (modal && !event.target.closest("dialog")?.contains(event.target)) modal.close();
            },
            true
          );
          document.addEventListener(
            "click",
            () => {
              globalThis.appClicks += 1;
            },
            true
          );
          document.addEventListener(
            "keydown",
            (event) => {
              if (event.key === "Escape" || event.key.toLowerCase() === "a") globalThis.appKeys += 1;
            },
            true
          );
          const modal = document.querySelector("#modal");
          modal.showModal();
          if (promotedBar) {
            const bar = document.querySelector('[data-testid="dev-build-bar"]');
            modal.appendChild(bar);
            bar.setAttribute("popover", "manual");
            bar.showPopover();
          }
        }, promotedBar);
        await page.addScriptTag({ content: script });
        const pick = page.locator(".wgse-ann-bar-btn[data-kind='pick']");
        assert.equal(
          await pick.evaluate((el) => {
            const r = el.getBoundingClientRect();
            return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === el;
          }),
          true,
          "Annotate remains reachable while the rest of the page is inert"
        );
        await pick.click();
        assert.equal(await page.locator("#modal").evaluate((el) => el.matches(":modal")), true);
        await page.locator("#inner").hover();
        assert.equal(await page.locator(".wgse-ann-highlight").isVisible(), true);
        await page.locator("#inner").click();
        const composer = page.locator(".wgse-ann-panel").first();
        await composer.waitFor({ state: "visible" });
        assert.match(await composer.locator(".wgse-ann-meta").innerText(), /button#inner/);
        const textarea = composer.locator("textarea");
        assert.equal(
          await textarea.evaluate((el) => {
            const r = el.getBoundingClientRect();
            return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === el;
          }),
          true,
          "Composer is hit-testable above the app modal"
        );
        await textarea.fill("A note inside the modal");
        assert.equal(await textarea.inputValue(), "A note inside the modal");
        await page.keyboard.press("Escape");
        assert.equal(await composer.isVisible(), false);
        assert.equal(await page.locator("#modal").evaluate((el) => el.matches(":modal")), true);
        await page.keyboard.press("Alt+Shift+A");
        assert.equal(await pick.getAttribute("data-active"), "true");
        await page.keyboard.press("Escape");
        assert.equal(await pick.getAttribute("data-active"), "false");
        assert.equal(await page.locator("#modal").evaluate((el) => el.matches(":modal")), true);
        assert.equal(await page.evaluate(() => globalThis.appKeys), 0);
        assert.equal(await page.evaluate(() => globalThis.appClicks), 0, "App never receives annotation clicks");

        await page.evaluate(() => {
          const nested = document.querySelector("#nested");
          document.body.prepend(nested);
          nested.showModal();
        });
        await pick.click();
        await page.locator("#nested-inner").click();
        await composer.waitFor({ state: "visible" });
        assert.match(await composer.locator(".wgse-ann-meta").innerText(), /button#nested-inner/);
        await textarea.fill("First nested note");
        await page.keyboard.press("Escape");
        await page.waitForFunction(() => document.activeElement === document.body);
        await page.keyboard.press("Alt+Shift+A");
        await page.locator("#nested-inner").click();
        await composer.waitFor({ state: "visible" });
        assert.match(await composer.locator(".wgse-ann-meta").innerText(), /button#nested-inner/);
        await textarea.fill("Another note in the top nested modal");
        assert.equal(await textarea.inputValue(), "Another note in the top nested modal");
        await page.keyboard.press("Escape");
        await page.evaluate(() => document.querySelector("#nested").close());
        await pick.click();
        await page.locator("#inner").click();
        await composer.waitFor({ state: "visible" });
        assert.match(await composer.locator(".wgse-ann-meta").innerText(), /button#inner/);
        await page.keyboard.press("Escape");
        await page.evaluate((promotedBar) => {
          document.querySelector("#modal").close();
          if (promotedBar) {
            const bar = document.querySelector('[data-testid="dev-build-bar"]');
            document.body.appendChild(bar);
            bar.showPopover();
          }
        }, promotedBar);
        const appClicksBefore = await page.evaluate(() => globalThis.appClicks);
        const buildText = page.locator(".dev-build-bar-right");
        await buildText.click();
        assert.equal(
          await page.evaluate(() => globalThis.appClicks),
          appClicksBefore + 1,
          "App capture handlers receive dev build bar clicks while annotation is off"
        );
        assert.equal(await pick.getAttribute("data-active"), "false");
        await pick.click();
        await page.locator("#underneath").click();
        await composer.waitFor({ state: "visible" });
        assert.match(await composer.locator(".wgse-ann-meta").innerText(), /button#underneath/);
        await page.keyboard.press("Escape");
        await page.evaluate(() => {
          const overlay = document.createElement("div");
          overlay.id = "app-overlay";
          overlay.setAttribute("popover", "manual");
          overlay.innerHTML = '<button id="popover-inner">Overlay action</button>';
          document.body.appendChild(overlay);
          overlay.showPopover();
        });
        await page.keyboard.press("Alt+Shift+A");
        await page.locator("#popover-inner").click();
        await composer.waitFor({ state: "visible" });
        assert.match(await composer.locator(".wgse-ann-meta").innerText(), /button#popover-inner/);
        assert.equal(
          await composer.locator("textarea").evaluate((el) => {
            const r = el.getBoundingClientRect();
            return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === el;
          }),
          true,
          "Composer is above an app popover opened after the annotation layer"
        );
        await page.keyboard.press("Escape");
        assert.equal(await page.locator("#app-overlay").evaluate((el) => el.matches(":popover-open")), true);
      } finally {
        await browser.close();
      }
    }
  );
}

test("dev_annotate_ui leaves inactive dev build bar events visible to the app", async (t) => {
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.route("**/__dev/annotations", (route) => route.fulfill({ json: { items: [], target: null } }));
  await page.route("http://annotate.test/", (route) => route.fulfill({ body: "<!doctype html>" }));
  await page.goto("http://annotate.test/");
  await page.setContent('<div data-testid="dev-build-bar"><span class="dev-build-bar-right">build</span></div>');
  await page.addScriptTag({ content: script });
  await page.evaluate(() => {
    globalThis.appBarEvents = [];
    for (const type of ["pointerdown", "click"]) {
      globalThis.addEventListener(type, (event) => globalThis.appBarEvents.push(event.type), true);
    }
  });
  await page.locator(".dev-build-bar-right").click();
  assert.deepEqual(await page.evaluate(() => globalThis.appBarEvents), ["pointerdown", "click"]);
  const pick = page.locator('.wgse-ann-bar-btn[data-kind="pick"]');
  assert.equal(await pick.getAttribute("data-active"), "false");
  await pick.click();
  assert.equal(await pick.getAttribute("data-active"), "true");
  assert.deepEqual(
    await page.evaluate(() => globalThis.appBarEvents),
    ["pointerdown", "click"],
    "Annotation controls still stop app outside-click handlers"
  );
});
