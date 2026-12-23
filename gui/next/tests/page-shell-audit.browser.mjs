import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, waitForLayoutSettled } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function openPage(t, width = 1440) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const context = await browser.newContext({ viewport: { width, height: 1000 }, colorScheme: "light" });
  t.after(() => context.close());
  const page = await context.newPage();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        ui: "next",
        appVersion: "1.0.0",
        setupRevision: 1,
        workspace: "/fixtures",
        bundleWorkspace: "/fixtures/app",
        path: "/fixtures/config.toml",
        target: "/fixtures/config.toml",
        remote: false,
        network: { mode: "off", consent: "approved", allowUpdateChecks: false },
        values: {},
      },
    })
  );
  await page.route("**/v1/library*", (route) => route.fulfill({ json: { version: "1", people: [], unassigned: [] } }));
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  await page.route("**/api/next/references", (route) =>
    route.fulfill({
      json: {
        status: {
          referenceLibrary: { path: "/fixtures/ref", exists: true },
          referenceGenomeLibrary: { available: true },
          genomes: [],
          annotations: {},
          vepCache: { versions: [] },
        },
        listing: { genomes: [{ code: "hs38", file: "hs38.fa.gz", build: "hg38", status: "missing", size_bytes: 0 }] },
        downloadsAvailable: true,
        removalAllowed: false,
      },
    })
  );
  await page.route("**/api/next/references/examples", (route) =>
    route.fulfill({
      json: {
        downloadsAvailable: true,
        examples: [
          { id: "tiny", label: "Tiny example", type: "VCF", size: "Small chromosome", files: 1, tags: ["vcf"] },
        ],
      },
    })
  );
  await page.route("**/api/next/tools", (route) =>
    route.fulfill({
      json: {
        status: "ok",
        tools: [{ name: "samtools", group: "mandatory", status: "installed", version: "1.21" }],
      },
    })
  );
  return { page, url };
}

test("#3037: tool checks do not change unrelated paragraph styles", async (t) => {
  const { page, url } = await openPage(t);
  const paragraphStyle = (el) => {
    const style = globalThis.getComputedStyle(el);
    return { fontSize: style.fontSize, marginTop: style.marginTop, marginBottom: style.marginBottom };
  };
  await page.goto(`${url}/next/references/genomes`);
  const headingCopy = page.locator("main .heading p").first();
  const baseline = await headingCopy.evaluate(paragraphStyle);

  for (const [route, button] of [
    ["settings", "Check installed programs"],
    ["setup", "Check again"],
  ]) {
    await page.goto(`${url}/next/${route}`);
    await page.getByRole("button", { name: button, exact: true }).waitFor();
    const paragraph = await headingCopy.evaluate(paragraphStyle);
    const unscoped = await page
      .locator("main style")
      .evaluateAll((styles) =>
        styles.flatMap((style) =>
          [...(style.sheet?.cssRules ?? [])].flatMap((rule) =>
            (rule.selectorText ?? "").split(",").filter((selector) => /^[a-z][\w-]*$/i.test(selector.trim()))
          )
        )
      );
    assert.deepEqual({ paragraph, unscoped }, { paragraph: baseline, unscoped: [] }, route);
  }
});

for (const width of [1920, 1440, 390]) {
  test(`Datasets shares inventory heading, gutters and external controls at ${width}px (#2907 A2)`, async (t) => {
    const { page, url } = await openPage(t, width);
    await page.goto(`${url}/next/references/genomes`);
    await page.getByRole("table", { name: "Reference genomes", exact: true }).waitFor();
    await waitForLayoutSettled(page);
    const reference = await page.locator(".page .heading").boundingBox();
    const referenceTitle = await page.getByRole("heading", { level: 1 }).boundingBox();
    await page.goto(`${url}/next/references/examples`);
    const table = page.getByRole("table", { name: "Public example data", exact: true });
    await table.waitFor();
    await waitForLayoutSettled(page);
    const heading = await page.locator(".page .heading").boundingBox();
    const title = await page.getByRole("heading", { level: 1 }).boundingBox();
    const controls = page.locator(".example-controls");
    const controlsBox = await controls.boundingBox();
    const sheet = await page.locator("section[aria-labelledby='public-examples'] > .sheet").boundingBox();
    const shell = await page.locator(".page").boundingBox();
    assert.equal(title.y - shell.y, width <= 800 ? 18 : 28);
    assert.equal(title.y, referenceTitle.y);
    assert.equal(title.x, referenceTitle.x);
    assert.equal(heading.width, reference.width);
    assert.equal(controlsBox.x, reference.x);
    assert.equal(controlsBox.width, reference.width);
    assert.equal(sheet.x, reference.x);
    assert.equal(sheet.width, reference.width);
    assert.equal(sheet.y - controlsBox.y - controlsBox.height, 8);
    assert.equal(await controls.evaluate((el) => el.closest(".sheet")), null);
    await assertMainFits(page);
  });

  test(`TasksPage uses section headings and gaps at ${width}px (#2907 A6)`, async (t) => {
    const { page, url } = await openPage(t, width);
    await page.goto(`${url}/next/tasks`);
    await page.locator(".task-group").first().waitFor();
    await waitForLayoutSettled(page);
    const groups = await page.locator(".task-group").evaluateAll((elements) =>
      elements.map((el) => {
        const h2 = el.querySelector("h2");
        const list = el.querySelector(".task-list");
        const bounds = el.getBoundingClientRect();
        const title = h2.getBoundingClientRect();
        return {
          top: bounds.top,
          bottom: bounds.bottom,
          size: globalThis.getComputedStyle(h2).fontSize,
          headingGap: globalThis.getComputedStyle(h2).marginBottom,
          listGap: list ? list.getBoundingClientRect().top - title.bottom : null,
        };
      })
    );
    assert.ok(groups.length > 1);
    for (const [index, group] of groups.entries()) {
      assert.equal(group.size, "15px");
      assert.equal(group.headingGap, "10px");
      if (group.listGap !== null) assert.equal(group.listGap, 10);
      if (index > 0) assert.equal(group.top - groups[index - 1].bottom, width <= 800 ? 22 : 28);
    }
    await assertMainFits(page);
  });

  test(`Ancestry uses guided-task source and section spacing at ${width}px (#2907 A8)`, async (t) => {
    const { page, url } = await openPage(t, width);
    await page.goto(`${url}/next/task/haplogroups`);
    await page.locator(".guided-source-card").waitFor();
    await waitForLayoutSettled(page);
    const ancestry = await page.locator(".guided-ancestry").evaluate((el) => {
      const heading = el.querySelector(".heading").getBoundingClientRect();
      const source = el.querySelector(".guided-source-card").getBoundingClientRect();
      return {
        guidedTask: el.classList.contains("guided-task"),
        gap: globalThis.getComputedStyle(el).gap,
        sourceGap: source.top - heading.bottom,
        margins: [...el.querySelectorAll(":scope > .guided-section")].map((section) => ({
          top: globalThis.getComputedStyle(section).marginTop,
          bottom: globalThis.getComputedStyle(section).marginBottom,
          gap: section.getBoundingClientRect().top - section.previousElementSibling.getBoundingClientRect().bottom,
        })),
      };
    });
    const gap = width <= 800 ? 22 : 28;
    assert.equal(ancestry.guidedTask, true);
    assert.equal(ancestry.gap, `${gap}px`);
    assert.equal(ancestry.sourceGap, gap);
    assert.ok(ancestry.margins.length > 0);
    for (const margins of ancestry.margins) assert.deepEqual(margins, { top: "0px", bottom: "0px", gap });
    await page.getByLabel("Made from").fill("/fixtures/kit.txt");
    const notice = page.locator(".ancestry-kit");
    await notice.waitFor();
    await waitForLayoutSettled(page);
    assert.deepEqual(
      await notice.evaluate((el) => ({
        before: el.getBoundingClientRect().top - el.previousElementSibling.getBoundingClientRect().bottom,
        after: el.nextElementSibling.getBoundingClientRect().top - el.getBoundingClientRect().bottom,
      })),
      { before: gap, after: gap }
    );
    await page.goto(`${url}/next/task/convert`);
    await page.locator(".guided-source-card").waitFor();
    const otherGap = await page
      .locator(".guided-task")
      .evaluate(
        (el) =>
          el.querySelector(".guided-source-card").getBoundingClientRect().top -
          el.querySelector(".heading").getBoundingClientRect().bottom
      );
    assert.equal(ancestry.sourceGap, otherGap);
    await assertMainFits(page);
  });

  test(`Reference inventory footnotes are borderless and gutter-aligned at ${width}px (#2907 A13)`, async (t) => {
    const { page, url } = await openPage(t, width);
    for (const route of ["genomes", "data"]) {
      await page.goto(`${url}/next/references/${route}`);
      const notes = page.locator(".table-footnotes");
      await notes.waitFor();
      await waitForLayoutSettled(page);
      const heading = await page.locator(".page .heading").boundingBox();
      const box = await notes.boundingBox();
      assert.equal(box.x, heading.x);
      assert.equal(box.width, heading.width);
      assert.deepEqual(
        await notes.evaluate((el) => {
          const style = globalThis.getComputedStyle(el);
          return { sheet: el.closest(".sheet") !== null, border: style.borderWidth, padding: style.padding };
        }),
        { sheet: false, border: "0px", padding: "0px" }
      );
      if (route === "genomes") {
        assert.equal(
          await notes
            .getByRole("link", { name: "Reference genomes, coordinates and liftover", exact: true })
            .getAttribute("href"),
          "/next/learn/reference"
        );
      } else {
        await notes.locator("summary").click();
        await notes.getByRole("region").waitFor();
        assert.equal(await notes.getByRole("region").isVisible(), true);
      }
      await assertMainFits(page);
    }
  });
}

test("Datasets shows a plain empty collection instead of an empty table (#2907 A2)", async (t) => {
  const { page, url } = await openPage(t);
  await page.route("**/api/next/references/examples", (route) =>
    route.fulfill({ json: { downloadsAvailable: true, examples: [] } })
  );
  await page.goto(`${url}/next/references/examples`);
  const empty = page.getByText("No public example data listed.", { exact: true });
  await empty.waitFor();
  assert.equal(await empty.evaluate((el) => el.closest(".sheet")), null);
  assert.equal(await page.getByRole("table", { name: "Public example data", exact: true }).count(), 0);
  assert.equal(
    await page.getByRole("button", { name: "Review All public example datasets…", exact: true }).isDisabled(),
    true
  );
});

test("ReferenceDataTable shows a filter miss rather than an empty collection (#2907 A3)", async (t) => {
  const { page, url } = await openPage(t);
  await page.goto(`${url}/next/references/data`);
  await page.getByRole("searchbox", { name: "Filter reference data", exact: true }).fill("no-such-inventory-record");
  await page.getByText("No items match this filter.", { exact: true }).waitFor();
  assert.equal(await page.getByText("No reference data listed.", { exact: true }).count(), 0);
});

test("Tools distinguishes an empty inventory from a filter miss (#2907 A3)", async (t) => {
  const { page, url } = await openPage(t);
  await page.goto(`${url}/next/programs`);
  const search = page.getByRole("searchbox", { name: "Filter programs", exact: true });
  await search.fill("no-such-inventory-record");
  await page.getByText("No programs match this filter.", { exact: true }).waitFor();
  assert.equal(await page.getByText("No programs listed.", { exact: true }).count(), 0);
  await page.route("**/api/next/tools", (route) => route.fulfill({ json: { status: "ok", tools: [] } }));
  await page.reload();
  const empty = page.getByText("No programs listed.", { exact: true });
  await empty.waitFor();
  assert.equal(await empty.evaluate((el) => el.closest(".sheet")), null);
  assert.equal(await page.getByText("No programs match this filter.", { exact: true }).count(), 0);
  await search.fill("still-no-records");
  assert.equal(await empty.isVisible(), true);
  assert.equal(await page.getByText("No programs match this filter.", { exact: true }).count(), 0);
});
