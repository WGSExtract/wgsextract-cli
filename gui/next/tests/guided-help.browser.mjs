import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { assertMainFits, launchBrowser, settledBoundingBoxes, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/anneb4/", import.meta.url));
const person = {
  id: "guided-help-person",
  name: "Guided Help",
  files: [
    {
      id: "source",
      name: "source.bam",
      path: "/data/source.bam",
      tag: "BAM",
      build: "hg38",
      depth: 32,
      size_gb: 1,
      status: "ready",
    },
  ],
};

test(
  "guided source caveat is an accessible info tooltip in both themes and narrow layouts",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: { people: [person], unassigned: [] } }));
    await page.goto(`${url}/next/task/microarray/${slugFor(person.id)}/${slugFor("source")}`);
    const source = page.getByRole("region", { name: "Source file" });
    const info = source.getByRole("button", { name: "Mean depth", exact: true });
    await info.waitFor();
    assert.equal(await source.locator("details").count(), 0);
    await source.locator(".guided-source-depth").getByRole("button", { name: "Mean depth", exact: true }).waitFor();
    assert.match(await source.locator(".guided-source-depth").innerText(), /32× mean depth/);
    await mkdir(output, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.evaluate((theme) => (document.documentElement.dataset.theme = theme), theme);
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
        if (width === 390) {
          const [target] = await settledBoundingBoxes(page, [info]);
          assert.ok(target.width >= 44 && target.height >= 44, `Info target is ${target.width}×${target.height}`);
        }
        await info.focus();
        const tooltip = page.getByRole("tooltip");
        await tooltip.waitFor();
        assert.equal(
          await tooltip.innerText(),
          "Average depth does not guarantee usable calls at the selected markers."
        );
        assert.equal(await info.getAttribute("aria-expanded"), "true");
        assert.equal(await info.getAttribute("aria-describedby"), await tooltip.getAttribute("id"));
        const bounds = await tooltip.boundingBox();
        assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= width);
        await assertMainFits(page);
        await page.screenshot({ path: `${output}/source-caveat-${theme}-${width}.png`, animations: "disabled" });
        await page.keyboard.press("Escape");
        assert.equal(await info.getAttribute("aria-expanded"), "false");
        assert.equal(await info.evaluate((button) => button === document.activeElement), true);
        await info.press("Enter");
        assert.equal(await info.getAttribute("aria-expanded"), "true");
        await page.keyboard.press("Escape");
        await info.evaluate((button) => button.blur());
      }
    }
    const touchContext = await browser.newContext({ hasTouch: true, viewport: { width: 1280, height: 900 } });
    t.after(() => touchContext.close());
    const touchPage = await touchContext.newPage();
    await touchPage.route(`${url}/v1/library*`, (route) =>
      route.fulfill({ json: { people: [person], unassigned: [] } })
    );
    await touchPage.goto(`${url}/next/task/microarray/${slugFor(person.id)}/${slugFor("source")}`);
    const touchInfo = touchPage
      .getByRole("region", { name: "Source file" })
      .getByRole("button", { name: "Mean depth", exact: true });
    await touchInfo.waitFor();
    assert.equal(await touchPage.evaluate(() => globalThis.matchMedia("(pointer: coarse)").matches), true);
    const touchTarget = await touchInfo.boundingBox();
    assert.ok(
      touchTarget.width >= 44 && touchTarget.height >= 44,
      `Coarse info target is ${touchTarget.width}×${touchTarget.height}`
    );
    await page.goto(`${url}/next/task/microarray`);
    await page.getByRole("textbox", { name: "Made from" }).waitFor();
    const manualSource = page.getByRole("region", { name: "Source file" });
    await manualSource.getByRole("button", { name: "Mean depth", exact: true }).waitFor();
    await page.getByRole("textbox", { name: "Made from" }).fill("/data/source.bam");
    await manualSource.getByText(person.name, { exact: true }).waitFor();
    assert.equal(await manualSource.getByRole("button", { name: "Mean depth", exact: true }).count(), 1);
    await page.route(`${url}/v1/library*`, (route) =>
      route.fulfill({ json: { people: [{ ...person, files: [] }], unassigned: [] } })
    );
    await page.goto(`${url}/next/task/microarray/${slugFor(person.id)}`);
    await page
      .getByRole("region", { name: "Source file" })
      .getByRole("button", { name: "Mean depth", exact: true })
      .waitFor();
  }
);

test(
  "guided source keeps its manual link and uses direct radios only without the library picker",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    const library = {
      people: [
        {
          ...person,
          files: [...person.files, { ...person.files[0], id: "second", name: "second.bam", path: "/data/second.bam" }],
        },
      ],
      unassigned: [],
    };
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: library }));
    await page.goto(`${url}/next/task/microarray/${slugFor(person.id)}/${slugFor("source")}`);
    const source = page.getByRole("region", { name: "Source file" });
    await source.getByRole("button", { name: "Change person or file…" }).waitFor();
    assert.equal(await source.locator("details").count(), 0);
    assert.equal(await source.getByRole("radio").count(), 0);
    const manual = source.getByRole("link", { name: "Use a different file" });
    assert.equal(await manual.getAttribute("href"), "/next/task/microarray");
    await mkdir(output, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.evaluate((theme) => (document.documentElement.dataset.theme = theme), theme);
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
        await assertMainFits(page);
        await page.screenshot({ path: `${output}/source-actions-${theme}-${width}.png`, animations: "disabled" });
      }
    }
    await manual.click();
    await page.waitForURL(`${url}/next/task/microarray`);
    await page.getByRole("textbox", { name: "Made from" }).waitFor();

    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.route(`${url}/api/next/settings*`, (route) => route.fulfill({ json: { remote: true, values: {} } }));
    await page.route(`${url}/api/next/library*`, (route) => route.fulfill({ json: library }));
    await page.goto(`${url}/next/task/microarray/${slugFor(person.id)}/${slugFor("source")}`);
    await source.getByRole("radio", { name: /second.bam/ }).waitFor();
    assert.equal(await source.getByRole("button", { name: "Change person or file…" }).count(), 0);
    assert.equal(await source.locator("details").count(), 0);
    await source.getByRole("radio", { name: /second.bam/ }).check();
    assert.equal(await source.getByRole("radio", { name: /second.bam/ }).isChecked(), true);
    await source.getByRole("link", { name: "Use a different file" }).waitFor();
  }
);
