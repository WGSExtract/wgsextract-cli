import assert from "node:assert/strict";
import { availableParallelism } from "node:os";
import test, { after, before, describe } from "node:test";
import { assertMainFits, HEALTH_ACKNOWLEDGED_KEY, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const SUITE_CONCURRENCY = Math.min(4, Math.max(2, availableParallelism()));

let sharedUrl;
let sharedBrowser;

async function openPage(t, options = {}) {
  const context = await sharedBrowser.newContext(options);
  let page;
  t.after(async () => {
    const errors = [];
    if (page && !page.isClosed()) {
      try {
        await page.close();
      } catch (error) {
        errors.push(error);
      }
    }
    try {
      await context.close();
    } catch (error) {
      errors.push(error);
    }
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "Layout polish page teardown failed");
  });
  page = await context.newPage();
  return page;
}

function isEndAligned(textAlign) {
  return textAlign === "end" || textAlign === "right";
}

function isStartAligned(textAlign) {
  return textAlign === "start" || textAlign === "left";
}

describe("layout polish (#2739)", { concurrency: SUITE_CONCURRENCY }, () => {
  const previewCleanups = [];
  const browserCleanups = [];
  const suiteAbort = new AbortController();
  const previewScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      previewCleanups.push(cleanup);
    },
  };
  const browserScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      browserCleanups.push(cleanup);
    },
  };

  before(async (t) => {
    const onAbort = () => suiteAbort.abort();
    t.signal.addEventListener("abort", onAbort, { once: true });
    try {
      const previewPromise = startPreview(previewScope);
      const browserPromise = launchBrowser(browserScope);
      void previewPromise.catch(() => suiteAbort.abort());
      void browserPromise.catch(() => suiteAbort.abort());
      const [previewResult, browserResult] = await Promise.allSettled([previewPromise, browserPromise]);
      if (previewResult.status === "rejected" || browserResult.status === "rejected") {
        const errors = [previewResult, browserResult]
          .filter((result) => result.status === "rejected")
          .map((result) => result.reason);
        throw errors.length === 1 ? errors[0] : new globalThis.AggregateError(errors, "Layout polish setup failed");
      }
      sharedUrl = previewResult.value;
      sharedBrowser = browserResult.value;
    } finally {
      t.signal.removeEventListener("abort", onAbort);
    }
  });

  after(async () => {
    const errors = [];
    for (const cleanup of [...previewCleanups.splice(0), ...browserCleanups.splice(0)].reverse()) {
      try {
        await cleanup();
      } catch (error) {
        errors.push(error);
      }
    }
    sharedUrl = undefined;
    sharedBrowser = undefined;
    suiteAbort.abort();
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "Layout polish teardown failed");
  });

  test("Installed programs right-aligns Actions header and buttons and uses top vertical alignment", async (t) => {
    const page = await openPage(t, { viewport: { width: 1440, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          ui: "next",
          appVersion: "1.0.0",
          setupRevision: 1,
          workspace: "/fixture",
          bundleWorkspace: "/fixture/app",
          path: "/fixture/config.toml",
          target: "/fixture/config.toml",
          remote: false,
          network: { mode: "manual", consent: "approved", allowUpdateChecks: false },
          values: {},
        },
      })
    );
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { version: "1", people: [], unassigned: [] } })
    );
    await page.route("**/api/next/tools", (route) =>
      route.fulfill({
        json: {
          status: "ok",
          cliVersion: "0.9.0",
          tools: [
            {
              name: "samtools",
              group: "mandatory",
              status: "installed",
              version: "1.21",
              location: "/fixture/bin/samtools",
              note: "Core alignment tool.",
            },
            {
              name: "bwa-mem2",
              group: "optional",
              environment: "bwa-mem2",
              status: "missing",
              canInstall: true,
              downloadSize: "48 MB",
            },
          ],
        },
      })
    );

    await page.goto(`${sharedUrl}/next/programs`, { waitUntil: "domcontentloaded" });
    const table = page.getByRole("table", { name: "Required and optional programs" });
    await table.waitFor();

    const actionsHeader = table.locator("thead th").last();
    const headerAlign = await actionsHeader.evaluate((el) => globalThis.getComputedStyle(el).textAlign);
    assert.ok(isEndAligned(headerAlign), `Expected Actions header right-aligned, got ${headerAlign}`);

    // Program column gets the lion's share (>50% of table width) and is wider than Actions.
    const colMetrics = await table.evaluate((tbl) => {
      const tableWidth = tbl.getBoundingClientRect().width;
      const ths = [...tbl.querySelectorAll("thead th")];
      return {
        tableWidth,
        programWidth: ths[0]?.getBoundingClientRect().width ?? 0,
        actionsWidth: ths[3]?.getBoundingClientRect().width ?? 0,
      };
    });
    assert.ok(
      colMetrics.programWidth > colMetrics.tableWidth * 0.5,
      `Expected Program column (${colMetrics.programWidth}px) > 50% of table (${colMetrics.tableWidth}px)`
    );
    assert.ok(
      colMetrics.programWidth > colMetrics.actionsWidth,
      `Expected Program column (${colMetrics.programWidth}px) wider than Actions (${colMetrics.actionsWidth}px)`
    );

    // #2907 E1: installed samtools has no duplicate Check again; only Install needs button alignment.
    assert.equal(await table.getByRole("button", { name: "Check again: samtools", exact: true }).count(), 0); // locator-guard: dynamic — composed program action
    assert.equal(await table.locator("tbody td[data-actions][data-empty]").count(), 1);
    const actionCells = table.locator("tbody td[data-actions]:not([data-empty])");
    const cellCount = await actionCells.count();
    assert.equal(cellCount, 1);
    for (let i = 0; i < cellCount; i += 1) {
      const cell = actionCells.nth(i);
      const metrics = await cell.evaluate((td) => {
        const style = globalThis.getComputedStyle(td);
        const padRight = Number.parseFloat(style.paddingRight) || 0;
        const cellRect = td.getBoundingClientRect();
        const control = td.querySelector("button, summary");
        const ctrlRect = control?.getBoundingClientRect();
        return {
          verticalAlign: style.verticalAlign,
          textAlign: style.textAlign,
          padRight,
          cellLeft: cellRect.left,
          cellRight: cellRect.right,
          cellMid: cellRect.left + cellRect.width / 2,
          ctrlRight: ctrlRect?.right ?? 0,
          ctrlMid: ctrlRect ? ctrlRect.left + ctrlRect.width / 2 : 0,
        };
      });
      assert.equal(metrics.verticalAlign, "top", "Program table action cells must use vertical-align: top");
      assert.ok(isEndAligned(metrics.textAlign), `Expected action cell text-align end/right, got ${metrics.textAlign}`);
      assert.ok(
        Math.abs(metrics.cellRight - metrics.padRight - metrics.ctrlRight) <= 4,
        `Expected action button flush with cell right padding: cellRight=${metrics.cellRight} padRight=${metrics.padRight} ctrlRight=${metrics.ctrlRight}`
      );
      assert.ok(
        metrics.ctrlMid > metrics.cellMid,
        `Expected action button right of cell midpoint: ctrlMid=${metrics.ctrlMid} cellMid=${metrics.cellMid}`
      );
    }

    // Expanding Details on samtools keeps the status/version/action cells aligned at the top of the row.
    const samtoolsRow = table.getByRole("row", { name: /samtools/ });
    await samtoolsRow.locator("details.tool-details summary").click();
    const rowTops = await samtoolsRow.locator("th, td").evaluateAll((cells) =>
      cells.map((el) => ({
        verticalAlign: globalThis.getComputedStyle(el).verticalAlign,
      }))
    );
    for (const cell of rowTops) {
      assert.equal(cell.verticalAlign, "top");
    }

    // Opening the Install disclosure keeps its prose left-aligned in a full-width expansion row.
    const bwaRow = table.getByRole("row", { name: /bwa-mem2/ });
    await bwaRow.getByRole("button", { name: "Install bwa-mem2", exact: true }).click();
    const disclosureAlign = await table
      .locator("#tool-bwa-mem2-install-disclosure .tool-disclosure")
      .evaluate((el) => globalThis.getComputedStyle(el).textAlign);
    assert.ok(
      isStartAligned(disclosureAlign),
      `Expected open tool disclosure text to remain start-aligned, got ${disclosureAlign}`
    );

    await assertMainFits(page);
  });

  test("Reference data and genomes align compact actions and list builds canonically", async (t) => {
    const page = await openPage(t, { viewport: { width: 1500, height: 920 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/api/next/references", (route) =>
      route.fulfill({
        json: {
          status: {
            referenceLibrary: { path: "/fixtures/ref", exists: true },
            referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
            genomes: [
              {
                name: "hs38DH.fa.gz",
                sizeBytes: 3_200_000_000,
                faiIndex: true,
                gziIndex: true,
                bwaIndex: true,
              },
            ],
            managedResources: {
              hg38: { "gene-map": "installed", "microarray-targets": "missing", dbsnp: "installed" },
              hg19: { "gene-map": "missing", "microarray-targets": "missing", dbsnp: "missing" },
            },
            annotations: {
              clinvar: {
                hg38: { installed: true, file: "/fixtures/ref/clinvar_hg38.vcf.gz" },
                hg19: { installed: true, file: "/fixtures/ref/clinvar_hg19.vcf.gz" },
              },
              gnomad: {
                hg38: { installed: true, file: "/fixtures/ref/gnomad_hg38.vcf.bgz" },
                hg19: { installed: false },
              },
            },
            gnomadReleases: {
              "2.1.1": {
                hg38: { installed: true, file: "/fixtures/ref/gnomad_hg38.vcf.bgz" },
                hg19: { installed: false },
              },
              4.1: { hg38: { installed: false } },
            },
            bootstrap: { installed: true, availableVersion: "2", updateAvailable: false },
            vepCache: { versions: [] },
          },
          listing: {
            genomes: [
              {
                code: "hs38DH",
                file: "hs38DH.fa.gz",
                build: "hg38",
                status: "installed",
                size_bytes: 3_200_000_000,
              },
              {
                code: "hg19",
                file: "hg19.fa.gz",
                build: "hg19",
                status: "missing",
                size_bytes: 0,
                remote_bytes: 950_000_000,
              },
            ],
          },
          removalAllowed: true,
          resourceRemovalAllowed: true,
          downloadsAvailable: true,
        },
      })
    );

    await page.goto(`${sharedUrl}/next/references/data`, { waitUntil: "domcontentloaded" });
    const dataTable = page.getByRole("table", { name: "Reference data" });
    await dataTable.waitFor();

    // 1. Headers for Size and Action are right-aligned.
    const headerAligns = await dataTable
      .locator("thead th")
      .evaluateAll((ths) =>
        ths.map((th) => ({ text: th.textContent?.trim(), textAlign: globalThis.getComputedStyle(th).textAlign }))
      );
    const sizeHeader = headerAligns.find((item) => item.text?.startsWith("Size"));
    const actionHeader = headerAligns.at(-1);
    assert.ok(
      sizeHeader && isEndAligned(sizeHeader.textAlign),
      `Expected Size header end-aligned: ${JSON.stringify(sizeHeader)}`
    );
    assert.ok(
      actionHeader && isEndAligned(actionHeader.textAlign),
      `Expected Action header end-aligned: ${JSON.stringify(actionHeader)}`
    );

    // Build labels retain canonical coordinate order without a badge for each build.
    for (const rowPattern of [/Microarray targets/, /VEP cache/, /ClinVar/, /gnomAD allele frequencies · v2\.1\.1/]) {
      const row = dataTable.getByRole("row", { name: rowPattern });
      assert.equal(await row.locator("td.build-cell .build-label").innerText(), "Build 37 · Build 38");
    }

    // 3. Size cells right-aligned + tabular-nums, vertical-align: top, and Action primary+secondary rows right-aligned.
    const gnomadRow = dataTable.getByRole("row", { name: /gnomAD allele frequencies · v2\.1\.1/ });
    const gnomadMetrics = await gnomadRow.evaluate((tr) => {
      const sizeCell = tr.querySelector("td.num");
      const actionCell = tr.querySelector("td[data-actions]");
      const primary = actionCell?.querySelector(".action-primary");
      const menuTrigger = actionCell?.querySelector(".action-menu > summary");
      const actionStyle = actionCell ? globalThis.getComputedStyle(actionCell) : null;
      const sizeStyle = sizeCell ? globalThis.getComputedStyle(sizeCell) : null;
      const cellRect = actionCell?.getBoundingClientRect();
      const padRight = actionStyle ? Number.parseFloat(actionStyle.paddingRight) || 0 : 0;
      const primaryBtns = primary ? [...primary.querySelectorAll("button, select")] : [];
      const primaryRight = primaryBtns.length
        ? Math.max(...primaryBtns.map((el) => el.getBoundingClientRect().right))
        : 0;
      const menuRect = menuTrigger?.getBoundingClientRect();
      const primaryRect = primary?.getBoundingClientRect();
      return {
        sizeAlign: sizeStyle?.textAlign,
        sizeTabular: sizeStyle?.fontVariantNumeric,
        sizeVAlign: sizeStyle?.verticalAlign,
        actionVAlign: actionStyle?.verticalAlign,
        actionAlign: actionStyle?.textAlign,
        cellRight: cellRect?.right ?? 0,
        cellMid: cellRect ? cellRect.left + cellRect.width / 2 : 0,
        padRight,
        primaryRight,
        primaryBottom: primaryRect?.bottom ?? 0,
        menuTop: menuRect?.top ?? 0,
        menuLeft: menuRect?.left ?? 0,
        menuRight: menuRect?.right ?? 0,
      };
    });
    assert.ok(isEndAligned(gnomadMetrics.sizeAlign), `Expected Size td end-aligned, got ${gnomadMetrics.sizeAlign}`);
    assert.match(gnomadMetrics.sizeTabular ?? "", /tabular-nums/);
    assert.equal(gnomadMetrics.sizeVAlign, "top");
    assert.equal(gnomadMetrics.actionVAlign, "top");
    assert.ok(isEndAligned(gnomadMetrics.actionAlign));
    assert.ok(
      gnomadMetrics.primaryRight <= gnomadMetrics.menuLeft || gnomadMetrics.primaryBottom <= gnomadMetrics.menuTop,
      `Primary action precedes the row menu: ${JSON.stringify(gnomadMetrics)}`
    );
    assert.ok(
      Math.abs(gnomadMetrics.cellRight - gnomadMetrics.padRight - gnomadMetrics.menuRight) <= 4,
      `Expected gnomAD row menu flush right: ${JSON.stringify(gnomadMetrics)}`
    );
    assert.equal(await gnomadRow.getByRole("menuitem").count(), 0, "Maintenance actions stay collapsed");
    await gnomadRow.getByRole("button", { name: "Actions for gnomAD allele frequencies" }).click();

    // 3b. Removal confirmation <dialog> inside a right-aligned action cell stays start-aligned (buttons end-aligned).
    await gnomadRow.getByRole("menuitem", { name: "Remove gnomAD allele frequencies · v2.1.1" }).click(); // locator-guard: dynamic — composed reference name and release
    const removeDialog = page.getByRole("dialog", { name: "Remove gnomAD allele frequencies · v2.1.1?" }); // locator-guard: dynamic — composed reference name and release
    await removeDialog.waitFor();
    const dialogMetrics = await removeDialog.evaluate((dialog) => {
      const heading = dialog.querySelector("h2");
      const impact = dialog.querySelector("p");
      const actions = dialog.querySelector(".job-dialog-actions");
      const buttons = actions ? [...actions.querySelectorAll("button")] : [];
      const actionsRect = actions?.getBoundingClientRect();
      const firstBtnRect = buttons[0]?.getBoundingClientRect();
      const lastBtnRect = buttons.at(-1)?.getBoundingClientRect();
      return {
        dialogAlign: globalThis.getComputedStyle(dialog).textAlign,
        headingAlign: heading ? globalThis.getComputedStyle(heading).textAlign : "",
        impactAlign: impact ? globalThis.getComputedStyle(impact).textAlign : "",
        actionsLeft: actionsRect?.left ?? 0,
        actionsRight: actionsRect?.right ?? 0,
        firstBtnLeft: firstBtnRect?.left ?? 0,
        lastBtnRight: lastBtnRect?.right ?? 0,
      };
    });
    assert.ok(
      isStartAligned(dialogMetrics.dialogAlign),
      `Expected dialog text-align start, got ${dialogMetrics.dialogAlign}`
    );
    assert.ok(
      isStartAligned(dialogMetrics.headingAlign),
      `Expected dialog h2 start-aligned, got ${dialogMetrics.headingAlign}`
    );
    assert.ok(
      isStartAligned(dialogMetrics.impactAlign),
      `Expected dialog p start-aligned, got ${dialogMetrics.impactAlign}`
    );
    assert.ok(
      Math.abs(dialogMetrics.actionsRight - dialogMetrics.lastBtnRight) <= 4 &&
        dialogMetrics.firstBtnLeft > dialogMetrics.actionsLeft + 10,
      `Expected dialog button row right-aligned: ${JSON.stringify(dialogMetrics)}`
    );
    await removeDialog.getByRole("button", { name: "Keep it" }).click();
    await removeDialog.waitFor({ state: "hidden" });

    // 4. Reference genomes table also right-aligns Action header and buttons with vertical-align: top.
    await page.goto(`${sharedUrl}/next/references/genomes`, { waitUntil: "domcontentloaded" });
    const genomesTable = page.getByRole("table", { name: "Reference genomes" });
    await genomesTable.waitFor();
    const genomesActionHeader = await genomesTable
      .locator("thead th")
      .last()
      .evaluate((el) => globalThis.getComputedStyle(el).textAlign);
    assert.ok(isEndAligned(genomesActionHeader), `Expected Reference genomes Action header right-aligned`);
    const missingGenomeRow = genomesTable.getByRole("row", { name: /hg19/i });
    const genomeActionMetrics = await missingGenomeRow.locator("td[data-actions]").evaluate((td) => {
      const style = globalThis.getComputedStyle(td);
      const padRight = Number.parseFloat(style.paddingRight) || 0;
      const cellRect = td.getBoundingClientRect();
      const btnRect = td.querySelector("button")?.getBoundingClientRect();
      return {
        verticalAlign: style.verticalAlign,
        cellRight: cellRect.right,
        cellMid: cellRect.left + cellRect.width / 2,
        padRight,
        btnRight: btnRect?.right ?? 0,
        btnMid: btnRect ? btnRect.left + btnRect.width / 2 : 0,
      };
    });
    assert.equal(genomeActionMetrics.verticalAlign, "top");
    assert.ok(
      Math.abs(genomeActionMetrics.cellRight - genomeActionMetrics.padRight - genomeActionMetrics.btnRight) <= 4
    );
    assert.ok(genomeActionMetrics.btnMid >= genomeActionMetrics.cellMid - 1);

    await assertMainFits(page);
  });

  test("Learn lessons and Glossary paragraphs align with their container width (no narrow ch chop)", async (t) => {
    const page = await openPage(t, { viewport: { width: 1440, height: 900 } });

    // 1. /next/learn (Index + Glossary)
    await page.goto(`${sharedUrl}/next/learn`, { waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { name: "Understand your genome" }).waitFor();

    const indexMetrics = await page.evaluate(() => {
      const learn = document.querySelector(".learn");
      const search = document.querySelector(".learn-search");
      const noteParagraphs = [...document.querySelectorAll(".learn-index-note p")].filter(
        (p) => (p.textContent?.length ?? 0) > 80
      );
      const glossaryIntro = document.querySelector(".v2-glossary > p.v2-muted");
      const glossaryDefs = [...document.querySelectorAll(".v2-glossary article p")].filter(
        (p) => !p.classList.contains("v2-glossary__links") && (p.textContent?.length ?? 0) > 80
      );
      return {
        learnWidth: learn?.getBoundingClientRect().width ?? 0,
        searchWidth: search?.getBoundingClientRect().width ?? 0,
        noteWidths: noteParagraphs.map((p) => p.getBoundingClientRect().width),
        glossaryIntroWidth: glossaryIntro?.getBoundingClientRect().width ?? 0,
        glossaryDefWidths: glossaryDefs.slice(0, 5).map((p) => p.getBoundingClientRect().width),
      };
    });

    assert.ok(indexMetrics.learnWidth > 750, `Expected .learn container > 750px, got ${indexMetrics.learnWidth}`);
    assert.ok(indexMetrics.noteWidths.length >= 2, "Expected at least 2 multi-line note paragraphs on /next/learn");
    for (const width of indexMetrics.noteWidths) {
      assert.ok(
        Math.abs(indexMetrics.learnWidth - width) <= 20,
        `Expected /next/learn note paragraph (${width}px) to match .learn container (${indexMetrics.learnWidth}px)`
      );
    }
    assert.ok(
      Math.abs(indexMetrics.searchWidth - indexMetrics.glossaryIntroWidth) <= 20,
      `Expected Glossary intro (${indexMetrics.glossaryIntroWidth}px) to match search bar (${indexMetrics.searchWidth}px)`
    );
    assert.ok(indexMetrics.glossaryDefWidths.length >= 3);
    for (const width of indexMetrics.glossaryDefWidths) {
      assert.ok(
        Math.abs(indexMetrics.searchWidth - width) <= 24,
        `Expected Glossary definition paragraph (${width}px) to match search bar (${indexMetrics.searchWidth}px)`
      );
    }

    // 2. /next/learn/dna (Lesson prose + diagram caption)
    await page.goto(`${sharedUrl}/next/learn/dna`, { waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { name: "DNA & genomes", exact: true }).waitFor();

    const lessonMetrics = await page.evaluate(() => {
      const learn = document.querySelector(".learn");
      const paragraphs = [...document.querySelectorAll(".learn-article .v2-section p")].filter(
        (p) => (p.textContent?.length ?? 0) > 100
      );
      const figure = document.querySelector(".v2-diagram");
      const caption = figure?.querySelector("figcaption");
      const figureStyle = figure ? globalThis.getComputedStyle(figure) : null;
      const figureInnerWidth =
        figure && figureStyle
          ? figure.getBoundingClientRect().width -
            (Number.parseFloat(figureStyle.paddingLeft) || 0) -
            (Number.parseFloat(figureStyle.paddingRight) || 0) -
            (Number.parseFloat(figureStyle.borderLeftWidth) || 0) -
            (Number.parseFloat(figureStyle.borderRightWidth) || 0)
          : 0;
      return {
        learnWidth: learn?.getBoundingClientRect().width ?? 0,
        paragraphWidths: paragraphs.slice(0, 6).map((p) => p.getBoundingClientRect().width),
        hasFigure: Boolean(figure),
        hasCaption: Boolean(caption),
        figureInnerWidth,
        captionWidth: caption?.getBoundingClientRect().width ?? 0,
      };
    });

    assert.ok(lessonMetrics.learnWidth > 750);
    assert.ok(lessonMetrics.paragraphWidths.length >= 3);
    for (const width of lessonMetrics.paragraphWidths) {
      assert.ok(
        Math.abs(lessonMetrics.learnWidth - width) <= 20,
        `Expected lesson paragraph (${width}px) to match .learn container (${lessonMetrics.learnWidth}px)`
      );
    }
    assert.ok(lessonMetrics.hasFigure, "Expected a .v2-diagram figure on /next/learn/dna");
    assert.ok(lessonMetrics.hasCaption, "Expected a figcaption inside .v2-diagram on /next/learn/dna");
    assert.ok(
      lessonMetrics.figureInnerWidth > 0 && lessonMetrics.captionWidth > 0,
      `Expected positive figure (${lessonMetrics.figureInnerWidth}px) and caption (${lessonMetrics.captionWidth}px) widths`
    );
    assert.ok(
      Math.abs(lessonMetrics.figureInnerWidth - lessonMetrics.captionWidth) <= 20,
      `Expected diagram caption (${lessonMetrics.captionWidth}px) to match diagram inner width (${lessonMetrics.figureInnerWidth}px)`
    );

    await assertMainFits(page);
  });

  test("Narrow pages align heading paragraphs to container width without 51ch chop", async (t) => {
    const page = await openPage(t, { viewport: { width: 1440, height: 900 } });
    await page.goto(`${sharedUrl}/next/jobs`, { waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { name: "Jobs", exact: true }).waitFor();

    const metrics = await page.evaluate(() => {
      const pageEl = document.querySelector('.page[data-width="narrow"]');
      const style = pageEl ? globalThis.getComputedStyle(pageEl) : null;
      const innerWidth =
        pageEl && style
          ? pageEl.getBoundingClientRect().width -
            (Number.parseFloat(style.paddingLeft) || 0) -
            (Number.parseFloat(style.paddingRight) || 0)
          : 0;
      const intro = pageEl?.querySelector(".heading p");
      return {
        innerWidth,
        introWidth: intro?.getBoundingClientRect().width ?? 0,
        introMaxWidth: intro ? globalThis.getComputedStyle(intro).maxWidth : "",
      };
    });

    assert.ok(metrics.innerWidth > 800, `Expected narrow page inner width > 800px, got ${metrics.innerWidth}`);
    assert.equal(metrics.introMaxWidth, "none", "Expected narrow page heading paragraph to have max-width: none");
    assert.ok(
      Math.abs(metrics.innerWidth - metrics.introWidth) <= 20,
      `Expected Jobs heading paragraph (${metrics.introWidth}px) to match narrow container (${metrics.innerWidth}px)`
    );
    await assertMainFits(page);
  });

  test("Narrow 480px viewport keeps zero vertical table shift during held Refresh on Reference pages", async (t) => {
    const page = await openPage(t, { viewport: { width: 480, height: 860 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    let holdRefresh = null;
    const payload = {
      status: {
        referenceLibrary: { path: "/fixtures/ref", exists: true },
        referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
        genomes: [{ name: "hs38DH.fa.gz", sizeBytes: 3_200_000_000, faiIndex: true, gziIndex: true }],
        managedResources: {
          hg38: { "gene-map": "installed" },
          hg19: { "gene-map": "missing" },
        },
        annotations: {},
        bootstrap: { installed: true, availableVersion: "2", updateAvailable: false },
        vepCache: { versions: [] },
      },
      listing: {
        genomes: [
          {
            code: "hs38DH",
            file: "hs38DH.fa.gz",
            build: "hg38",
            status: "installed",
            size_bytes: 3_200_000_000,
          },
        ],
      },
      removalAllowed: false,
      resourceRemovalAllowed: false,
      downloadsAvailable: true,
    };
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
          network: { mode: "manual", consent: "approved", allowUpdateChecks: false },
          values: {},
        },
      })
    );
    await page.route("**/v1/library*", (route) =>
      route.fulfill({ json: { version: "1", people: [], unassigned: [] } })
    );
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/api/next/references", async (route) => {
      if (holdRefresh) await holdRefresh.promise;
      return route.fulfill({ json: payload });
    });

    for (const [path, tableName] of [
      ["/next/references/genomes", "Reference genomes"],
      ["/next/references/data", "Reference data"],
    ]) {
      await page.goto(`${sharedUrl}${path}`, { waitUntil: "domcontentloaded" });
      const table = page.getByRole("table", { name: tableName });
      await table.waitFor();
      const beforeY = await table.evaluate((el) => Math.round(el.getBoundingClientRect().y));
      holdRefresh = Promise.withResolvers();
      await page.getByRole("button", { name: "Refresh" }).click();
      await page.locator(".refresh-status").getByText("Checking reference library…").waitFor();
      const duringY = await table.evaluate((el) => Math.round(el.getBoundingClientRect().y));
      assert.equal(
        duringY,
        beforeY,
        `Table shifted vertically during Refresh at 480px on ${path}: before=${beforeY}, during=${duringY}`
      );
      holdRefresh.resolve();
      holdRefresh = null;
      await page.waitForFunction(() => !document.querySelector(".refresh-status span"));
      const afterY = await table.evaluate((el) => Math.round(el.getBoundingClientRect().y));
      assert.equal(
        afterY,
        beforeY,
        `Table shifted vertically after Refresh at 480px on ${path}: before=${beforeY}, after=${afterY}`
      );
      await assertMainFits(page);
    }
  });

  test("Standard-width notices and Person summary paragraphs fill their container width without 76ch chop", async (t) => {
    const page = await openPage(t, { viewport: { width: 1600, height: 900 } });
    await page.addInitScript((key) => globalThis.localStorage.removeItem(key), HEALTH_ACKNOWLEDGED_KEY);
    await page.goto(`${sharedUrl}/next/tasks`, { waitUntil: "domcontentloaded" });
    const notice = page.locator(".notice.health-gate");
    await notice.waitFor();
    const metrics = await notice.evaluate((el) => {
      const p = el.querySelector("p");
      const pageEl = el.closest(".page");
      const pageStyle = pageEl ? globalThis.getComputedStyle(pageEl) : null;
      const pageInnerWidth =
        pageEl && pageStyle
          ? pageEl.getBoundingClientRect().width -
            (Number.parseFloat(pageStyle.paddingLeft) || 0) -
            (Number.parseFloat(pageStyle.paddingRight) || 0)
          : 0;
      const body = p?.parentElement;
      return {
        pageInnerWidth,
        noticeWidth: el.getBoundingClientRect().width,
        bodyWidth: body?.getBoundingClientRect().width ?? 0,
        pWidth: p?.getBoundingClientRect().width ?? 0,
        pMaxWidth: p ? globalThis.getComputedStyle(p).maxWidth : "",
      };
    });
    assert.ok(metrics.pageInnerWidth > 1100, `Expected wide standard page > 1100px, got ${metrics.pageInnerWidth}`);
    assert.ok(
      Math.abs(metrics.pageInnerWidth - metrics.noticeWidth) <= 10,
      `Expected .notice container (${metrics.noticeWidth}px) to remain full-width (${metrics.pageInnerWidth}px)`
    );
    assert.equal(metrics.pMaxWidth, "none", "Expected .notice p to fill container without global 76ch cap");
    assert.ok(
      Math.abs(metrics.bodyWidth - metrics.pWidth) <= 10,
      `Expected .notice p (${metrics.pWidth}px) to match notice body (${metrics.bodyWidth}px)`
    );
    await assertMainFits(page);

    // Person page section.summary > p.empty fills its container width on 1920px rather than clamping to ~660px.
    await page.setViewportSize({ width: 1920, height: 1080 });
    const personId = "d".repeat(32);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/v1/library*", (route) =>
      route.fulfill({
        json: {
          version: "1",
          people: [
            {
              id: personId,
              name: "Ada Lovelace",
              files: [
                {
                  id: "e".repeat(64),
                  name: "ada.bam",
                  location: "/fixtures/ada.bam",
                  kind: "BAM",
                  build: "GRCh37",
                  size_bytes: 18_000_000,
                  status: "ready",
                  readiness: { index: "missing" },
                },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.goto(`${sharedUrl}/next/people/${slugFor(personId)}`, { waitUntil: "domcontentloaded" });
    const emptyLineage = page.locator("section.summary > p.empty");
    await emptyLineage.waitFor();
    const summaryMetrics = await emptyLineage.evaluate((p) => {
      const section = p.closest("section.summary");
      return {
        sectionWidth: Math.round(section?.getBoundingClientRect().width ?? 0),
        pWidth: Math.round(p.getBoundingClientRect().width),
        pMaxWidth: globalThis.getComputedStyle(p).maxWidth,
      };
    });
    assert.equal(summaryMetrics.pMaxWidth, "none", "Expected section.summary > p.empty to have max-width: none");
    assert.ok(
      summaryMetrics.pWidth > 760,
      `Expected section.summary > p.empty (${summaryMetrics.pWidth}px) not to clamp at ~660px`
    );
    assert.ok(
      Math.abs(summaryMetrics.sectionWidth - summaryMetrics.pWidth) <= 10,
      `Expected section.summary > p.empty (${summaryMetrics.pWidth}px) to match section width (${summaryMetrics.sectionWidth}px)`
    );
    await assertMainFits(page);
  });

  for (const width of [1440, 390]) {
    test(`Genome viewer landing shares Reference genomes heading position and content gutters at ${width}px (#2907)`, async (t) => {
      const page = await openPage(t, { viewport: { width, height: 900 } });
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });
      let files = [
        {
          id: "a".repeat(64),
          name: "sample.cram",
          location: "/fixtures/sample.cram",
          kind: "CRAM",
          build: "GRCh38",
          size_bytes: 2_000_000,
          status: "ready",
        },
      ];
      await page.route("**/v1/library*", (route) =>
        route.fulfill({ json: { version: "1", people: [], unassigned: files } })
      );
      await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
      await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));

      await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: { viewerStrings: {} } } }));
      await page.goto(`${sharedUrl}/next/references/genomes`);
      await page.getByRole("heading", { level: 1, name: "Reference genomes", exact: true }).waitFor();
      const reference = await page.locator(".page .heading").boundingBox();
      const referenceTitle = await page.getByRole("heading", { level: 1 }).boundingBox();

      await page.goto(`${sharedUrl}/next/viewer`);
      await page.getByRole("button", { name: "Open sample.cram in genome viewer" }).waitFor(); // locator-guard: dynamic — fixture filename
      const heading = await page.locator(".page .heading").boundingBox();
      const title = await page.getByRole("heading", { level: 1 }).boundingBox();
      const tracks = await page.locator(".track-list").boundingBox();
      assert.equal(await page.getByRole("heading", { level: 1 }).count(), 1);
      assert.ok(Math.abs(title.y - referenceTitle.y) <= 1, "Landing title must use inventory page top padding");
      assert.ok(Math.abs(title.x - referenceTitle.x) <= 1, "Landing title must use inventory centering and gutter");
      assert.ok(Math.abs(heading.width - reference.width) <= 1, "Landing heading must span inventory content");
      assert.ok(Math.abs(tracks.x - reference.x) <= 1, "Tracks must align with inventory left gutter");
      assert.ok(Math.abs(tracks.width - reference.width) <= 1, "Tracks must span inventory content gutters");
      const sources = page.locator(".source-choices");
      await sources.locator("details.manual-files").waitFor();
      assert.equal(
        await sources.locator(":scope > details").count(),
        2,
        "Manual and remote remain separate disclosures"
      );
      const sourceBox = await sources.boundingBox();
      assert.ok(sourceBox.y + sourceBox.height <= tracks.y, "Source choices must precede Library tracks");
      assert.equal(await page.locator(".track-list.sheet-rows .sheet-row").count(), 1);
      await assertMainFits(page);

      files = [];
      await page.reload();
      const empty = page.locator("section[aria-labelledby='viewer-tracks'] > p");
      await empty.waitFor();
      assert.equal(await empty.evaluate((element) => element.closest(".sheet") === null), true);
      await assertMainFits(page);

      await page.route("**/api/manifest", (route) => route.fulfill({ status: 503, json: {} }));
      await page.reload();
      const failure = page.locator('.source-choices > p[role="alert"]');
      await failure.waitFor();
      const padding = await failure.evaluate((el) =>
        Number.parseFloat(globalThis.getComputedStyle(el).paddingInlineStart)
      );
      assert.ok(padding >= 12, "Viewer label failure must have sheet padding");
      const divider = await page
        .locator(".source-choices > details")
        .evaluate((el) => globalThis.getComputedStyle(el).borderBlockStartWidth);
      assert.equal(divider, "1px", "Remote source must have a divider after the failure");
      await assertMainFits(page);
    });
  }

  test("Genome viewer How to read it renders as a full-width two-column card on 1920px and stacks cleanly on 390px", async (t) => {
    const page = await openPage(t, { viewport: { width: 1920, height: 1080 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const file = {
      id: "a".repeat(64),
      name: "sample.cram",
      location: "/fixtures/sample.cram",
      kind: "CRAM",
      build: "GRCh38",
      size_bytes: 2_000_000,
      status: "ready",
    };
    await page.route("**/v1/library*", (route) =>
      route.fulfill({ json: { version: "1", people: [], unassigned: [file] } })
    );
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/api/manifest", (route) =>
      route.fulfill({
        json: {
          localizationCode: "en",
          labels: {
            layoutDirection: "ltr",
            viewerStrings: {
              snapshot: "Snapshot",
              nextOverlays: "Extra tracks",
              nextOverlayHelp: "Add BED tracks",
              nextApplyOverlays: "Apply",
              nextClearOverlays: "Clear",
            },
          },
        },
      })
    );
    await page.route("**/api/viewer/open-context", (route) =>
      route.fulfill({
        json: {
          id: "viewer-session-1",
          locus: "chr1:1-1000",
          files: {
            reference: { name: "hs38.fa.gz", fastaUrl: "/viewer/ref", indexUrl: "/viewer/ref.fai" },
            tracks: [{ name: "sample.cram", format: "cram", url: "/viewer/track", indexUrl: "/viewer/track.crai" }],
          },
        },
      })
    );
    await page.route("**/viewer/context", (route) =>
      route.fulfill({ contentType: "text/html", body: "<!doctype html><html><body>viewer</body></html>" })
    );
    await page.route("**/api/viewer/close", (route) => route.fulfill({ json: { ok: true } }));

    await page.goto(`${sharedUrl}/next/viewer`, { waitUntil: "domcontentloaded" });
    await page.getByRole("button", { name: "Open sample.cram in genome viewer" }).click(); // locator-guard: dynamic — fixture filename
    const guide = page.locator("section.viewer-guide");
    await guide.waitFor();

    const desktopMetrics = await page.evaluate(() => {
      const canvas = document.querySelector("iframe.viewer-canvas");
      const section = document.querySelector("section.viewer-guide");
      const paragraphs = section ? [...section.querySelectorAll("p")] : [];
      return {
        hasSheet: section?.classList.contains("sheet") && section?.classList.contains("sheet-pad"),
        canvasWidth: canvas?.getBoundingClientRect().width ?? 0,
        guideWidth: section?.getBoundingClientRect().width ?? 0,
        paragraphs: paragraphs.map((p) => {
          const rect = p.getBoundingClientRect();
          return {
            x: Math.round(rect.x),
            y: Math.round(rect.y),
            width: Math.round(rect.width),
            maxWidth: globalThis.getComputedStyle(p).maxWidth,
          };
        }),
      };
    });

    assert.equal(desktopMetrics.hasSheet, true, "section.viewer-guide must be styled as a .sheet.sheet-pad card");
    assert.ok(
      desktopMetrics.canvasWidth > 1400,
      `Expected wide viewer canvas > 1400px, got ${desktopMetrics.canvasWidth}`
    );
    assert.ok(
      Math.abs(desktopMetrics.canvasWidth - desktopMetrics.guideWidth) <= 6,
      `Expected viewer-guide (${desktopMetrics.guideWidth}px) to match canvas width (${desktopMetrics.canvasWidth}px)`
    );
    assert.equal(desktopMetrics.paragraphs.length, 2);
    for (const para of desktopMetrics.paragraphs) {
      assert.equal(para.maxWidth, "none", "viewer-guide paragraphs must not be capped at 76ch");
      assert.ok(para.width > 600, `Expected wide two-column paragraph > 600px on 1920px viewport, got ${para.width}px`);
    }
    assert.ok(
      Math.abs(desktopMetrics.paragraphs[0].y - desktopMetrics.paragraphs[1].y) <= 4,
      `Expected two-column desktop guide layout: ${JSON.stringify(desktopMetrics.paragraphs)}`
    );
    assert.ok(
      desktopMetrics.paragraphs[1].x > desktopMetrics.paragraphs[0].x + 400,
      `Expected second column right of first column: ${JSON.stringify(desktopMetrics.paragraphs)}`
    );
    await assertMainFits(page);

    // 390px mobile stacks cleanly to 1 column without horizontal overflow.
    await page.setViewportSize({ width: 390, height: 844 });
    const mobileMetrics = await guide.locator("p").evaluateAll((ps) =>
      ps.map((p) => {
        const rect = p.getBoundingClientRect();
        return { x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width) };
      })
    );
    assert.equal(mobileMetrics.length, 2);
    assert.ok(
      mobileMetrics[1].y > mobileMetrics[0].y + 20,
      `Expected viewer-guide paragraphs to stack vertically at 390px: ${JSON.stringify(mobileMetrics)}`
    );
    await assertMainFits(page);
  });

  test("Microarray sticky action bar stays compact (<=76px) with zero horizontal overflow at 1920px, 1440px and 390px", async (t) => {
    const page = await openPage(t, { viewport: { width: 1920, height: 1080 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const person = {
      id: "b".repeat(32),
      name: "Ada Lovelace",
      files: [
        {
          id: "c".repeat(64),
          name: "ada.bam",
          location: "/fixtures/ada.bam",
          kind: "BAM",
          build: "GRCh38",
          size_bytes: 3_000_000_000,
          status: "ready",
        },
      ],
    };
    await page.route("**/v1/library*", (route) =>
      route.fulfill({ json: { version: "1", people: [person], unassigned: [] } })
    );
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: {
          ready: true,
          diagnostics: [],
          estimated_seconds: 120,
          output_bytes: 45_000_000,
        },
      })
    );

    await page.goto(`${sharedUrl}/next/task/microarray`, { waitUntil: "domcontentloaded" });
    const bar = page.locator(".guided-action.sticky-actions");
    await bar.waitFor();

    for (const viewport of [
      { width: 1920, height: 1080 },
      { width: 1440, height: 900 },
    ]) {
      await page.setViewportSize(viewport);
      const metrics = await page.evaluate(() => {
        const main = document.querySelector("main");
        const sticky = document.querySelector(".guided-action.sticky-actions");
        return {
          docScrollWidth: document.documentElement.scrollWidth,
          innerWidth: globalThis.innerWidth,
          mainScrollWidth: main?.scrollWidth ?? 0,
          mainClientWidth: main?.clientWidth ?? 0,
          barHeight: Math.round(sticky?.getBoundingClientRect().height ?? 0),
        };
      });
      assert.ok(
        metrics.docScrollWidth <= metrics.innerWidth,
        `Document overflow at ${viewport.width}px: scrollWidth=${metrics.docScrollWidth} innerWidth=${metrics.innerWidth}`
      );
      assert.ok(
        metrics.mainScrollWidth <= metrics.mainClientWidth,
        `Main overflow at ${viewport.width}px: scrollWidth=${metrics.mainScrollWidth} clientWidth=${metrics.mainClientWidth}`
      );
      assert.ok(
        metrics.barHeight > 0 && metrics.barHeight <= 76,
        `Expected compact sticky bar <= 76px at ${viewport.width}px, got ${metrics.barHeight}px`
      );
      await assertMainFits(page);
    }

    await page.setViewportSize({ width: 390, height: 844 });
    await assertMainFits(page);
  });
});
