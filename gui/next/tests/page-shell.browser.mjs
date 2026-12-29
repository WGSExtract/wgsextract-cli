import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function openPage(t, width) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width, height: 900 }, colorScheme: "light" });
  return { page, url };
}

async function installedSettings(page) {
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "page-shell-fixture";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        ui: "next",
        appVersion: "1.0.0",
        setupRevision: 4,
        workspace: "/fixture",
        bundleWorkspace: "/fixture/app",
        path: "/fixture/config.toml",
        target: "/fixture/config.toml",
        network: { mode: "off", consent: "deferred", allowUpdateChecks: false },
        values: { output_directory: "", temp_directory: "", keep_awake: false },
      },
    })
  );
  await page.route("**/v1/library*", (route) => route.fulfill({ json: { version: "1", people: [], unassigned: [] } }));
}

for (const width of [1440, 390]) {
  test(`#2907 A9: Learn keeps its reading column with shared headings, gutters and rhythm at ${width}px`, async (t) => {
    const { page, url } = await openPage(t, width);
    for (const route of ["learn", "learn/glossary", "learn/dna"]) {
      await page.goto(`${url}/next/${route}`);
      await page.locator(".learn .heading h1").waitFor();
      const metrics = await page.locator(".learn").evaluate((learn) => {
        const shell = learn.closest(".page");
        const shellStyle = globalThis.getComputedStyle(shell);
        const heading = learn.querySelector(".heading");
        const titleStyle = globalThis.getComputedStyle(heading.querySelector("h1"));
        return {
          gutter: learn.getBoundingClientRect().left - shell.getBoundingClientRect().left,
          expectedGutter: Number.parseFloat(shellStyle.paddingLeft),
          width: learn.getBoundingClientRect().width,
          titleSize: titleStyle.fontSize,
          titleLeading: titleStyle.lineHeight,
          subtitleGap: globalThis.getComputedStyle(heading.querySelector(".learn-intro")).marginTop,
          headingMargin: globalThis.getComputedStyle(heading).marginBottom,
          sectionSize: globalThis.getComputedStyle(learn.querySelector("h2")).fontSize,
          gap: globalThis.getComputedStyle(learn.querySelector(".learn-article") ?? learn).rowGap,
          sectionGap: globalThis.getComputedStyle(learn.querySelector(".v2-section")).rowGap,
        };
      });
      assert.deepEqual(metrics, {
        gutter: width === 390 ? 16 : 32,
        expectedGutter: width === 390 ? 16 : 32,
        width: width === 390 ? 358 : 796,
        titleSize: "26px",
        titleLeading: "29.9px",
        subtitleGap: "4px",
        headingMargin: "0px",
        sectionSize: "15px",
        gap: width === 390 ? "22px" : "28px",
        sectionGap: "10px",
      });
      assert.equal(await page.locator(".learn .heading h1").count(), 1);
      assert.deepEqual(
        await page
          .locator(".learn h3")
          .evaluateAll((headings) => headings.map((el) => globalThis.getComputedStyle(el).fontSize)),
        Array(await page.locator(".learn h3").count()).fill("14px")
      );
      const titleWidth = await page.locator(".learn .heading h1").evaluate((el) => {
        const range = document.createRange();
        range.selectNodeContents(el);
        return { box: el.getBoundingClientRect().width, text: range.getBoundingClientRect().width };
      });
      if (width > 390) assert.ok(Math.abs(titleWidth.box - titleWidth.text) < 1, JSON.stringify(titleWidth));
      await assertMainFits(page);
    }
  });

  test(`#2907 A11: demo Programs has no empty heading actions at ${width}px`, async (t) => {
    const { page, url } = await openPage(t, width);
    await page.goto(`${url}/next/programs`);
    await page.getByRole("heading", { level: 1, name: "Installed programs", exact: true }).waitFor();
    assert.equal(await page.locator(".tool-inventory .heading .refresh-slot").count(), 0);
    await assertMainFits(page);
  });

  test(`#2907 A10: demo Setup and Settings share the heading and Setup uses section spacing at ${width}px`, async (t) => {
    const { page, url } = await openPage(t, width);
    for (const [route, title] of [
      ["setup", "Welcome to WGS Extract"],
      ["settings", "Settings"],
    ]) {
      await page.goto(`${url}/next/${route}`);
      const heading = page.locator(".page .heading");
      await heading.getByRole("heading", { name: title, exact: true }).waitFor();
      assert.equal(await heading.locator("p").count(), 1);
      assert.deepEqual(
        await heading.evaluate((el) => ({
          gap: globalThis.getComputedStyle(el).marginBottom,
          subtitle: globalThis.getComputedStyle(el.querySelector("p")).marginTop,
        })),
        { gap: width === 390 ? "22px" : "28px", subtitle: "4px" }
      );
      await assertMainFits(page);
    }
    await installedSettings(page);
    await page.goto(`${url}/next/setup`);
    await page.locator(".setup-steps").waitFor();
    assert.deepEqual(
      await page.locator(".setup-steps > li > h2").evaluateAll((elements) =>
        elements.map((el) => ({
          size: globalThis.getComputedStyle(el).fontSize,
          gap: globalThis.getComputedStyle(el).marginBottom,
        }))
      ),
      Array(3).fill({ size: "15px", gap: "10px" })
    );
    await assertMainFits(page);
  });

  test(`#2907 A11: Programs keeps exactly one return action in its heading at ${width}px`, async (t) => {
    const { page, url } = await openPage(t, width);
    const from = "task/variants?op=call%2Fsmall";
    await installedSettings(page);
    await page.goto(`${url}/next/programs?tool=freebayes&from=${encodeURIComponent(from)}`);
    const back = page.getByRole("link", { name: "Back to your task", exact: true });
    await back.waitFor();
    assert.equal(await back.count(), 1);
    assert.equal(
      await page
        .locator(".heading .utility-actions")
        .getByRole("link", { name: "Back to your task", exact: true })
        .count(),
      1
    );
    assert.equal(await back.getAttribute("href"), `/next/${from}`);
    assert.equal(await page.locator(".tool-inventory > .heading:first-child").count(), 1);
    await assertMainFits(page);
    await back.click();
    await page.waitForURL(`${url}/next/${from}`);
  });

  test(`#2907 A12: unavailable entities and stale assignments retain a heading and recovery state at ${width}px`, async (t) => {
    const { page, url } = await openPage(t, width);
    for (const [route, title, state, message, href] of [
      ["people/abc123", "Library", ".empty-state", "This person isn’t available in the library.", "/next/"],
      ["files/abc123", "Library", ".empty-state", "This file is no longer in your library.", "/next/"],
      ["tasks/abc123", "Tasks", ".state-notice", "This person isn’t available in the library.", "/next/tasks"],
    ]) {
      // The heading renders before the library request resolves. Hold that request
      // until the heading is visible to exercise that ordering on every run.
      const libraryGate = Promise.withResolvers();
      t.after(libraryGate.resolve);
      const libraryRoute = async (request) => {
        await libraryGate.promise;
        await request.continue();
      };
      const libraryMatch = (target) => target.pathname === "/v1/library";
      await page.route(libraryMatch, libraryRoute);
      await page.goto(`${url}/next/${route}`);
      await page.locator(".page .heading").getByRole("heading", { name: title, exact: true }).waitFor();
      assert.equal(await page.locator(".page h1").count(), 1);
      libraryGate.resolve();
      const recovery = page.locator(`.page > ${state}`);
      await recovery.getByText(message, { exact: true }).waitFor();
      await page.unroute(libraryMatch, libraryRoute);
      assert.equal(await recovery.getByText(message, { exact: true }).count(), 1);
      assert.equal(await recovery.locator("a").getAttribute("href"), href);
      assert.equal(await page.locator(`.sheet ${state}`).count(), 0);
      await assertMainFits(page);
    }
    // #2907 A12: a missing file scoped to a known person still returns to that person.
    const personHref = `/next/people/fixture-person-${slugFor("page-shell-person")}`;
    await page.route("**/v1/library*", (route) =>
      route.fulfill({
        json: {
          version: "1",
          people: [{ id: "page-shell-person", name: "Fixture person", files: [] }],
          unassigned: [],
        },
      })
    );
    await page.goto(`${url}${personHref}/files/abc123`);
    const fileRecovery = page.locator(".page > .empty-state");
    await fileRecovery.getByRole("heading", { name: "This file is no longer in your library.", exact: true }).waitFor();
    assert.equal(await fileRecovery.locator("a").getAttribute("href"), personHref);
    assert.equal(await fileRecovery.locator("a").textContent(), "Fixture person");
    await installedSettings(page);
    await page.goto(`${url}/next/add/file/abc123`);
    await page.locator(".heading").getByRole("heading", { name: "Choose a person", exact: true }).waitFor();
    const notice = page.locator(".page > .state-notice");
    await notice.getByText("The genome file changed. Choose it again before adding it.", { exact: true }).waitFor();
    assert.equal(await notice.getAttribute("role"), "status");
    assert.equal(await notice.innerText(), "The genome file changed. Choose it again before adding it.");
    assert.equal(
      await page.getByRole("banner").getByRole("link", { name: "Library", exact: true }).getAttribute("href"),
      "/next/"
    );
    await assertMainFits(page);
  });
}
