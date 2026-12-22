import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function withPage(browser, options, fn) {
  const page = await browser.newPage(options);
  try {
    return await fn(page);
  } finally {
    await page.close();
  }
}

test("German Learn renders translated lessons and glossary at 1024px", async (t) => {
  const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);
  const page = await browser.newPage({ locale: "de-DE", viewport: { width: 1024, height: 800 } });
  await page.goto(`${url}/next/learn`);
  await page.getByRole("heading", { name: "Das eigene Genom verstehen" }).waitFor(); // locator-guard: dynamic — translation under test
  assert.equal(await page.getByRole("heading", { name: "Understand your genome" }).count(), 0);
  await assertMainFits(page);
  await page.getByRole("link", { name: /^1\s*DNA und Genome/ }).click();
  await page.getByRole("heading", { name: "DNA und Genome", exact: true }).waitFor(); // locator-guard: dynamic — translation under test
  await page.getByText(/Ihre Zellen tragen einen von Ihren Eltern geerbten Text/).waitFor();
  await page.getByText(/Basenpaar \(bp\)\. Meldet ein Labor/).waitFor();
  await page.getByText(/Kern-DNA befindet sich in den Chromosomen\. Die meisten/).waitFor();
  await assertMainFits(page);
  await page.locator("#dna").getByRole("link", { name: "DNA", exact: true }).click();
  const definition = page.locator("#term-dna");
  await definition.getByText("Desoxyribonukleinsäure", { exact: false }).waitFor(); // locator-guard: dynamic — translation under test
  await definition.getByText(/Doppelsträngiges Molekül in Zellen/).waitFor();
  assert.equal(await definition.getByText(/Double-stranded molecule inside cells/).count(), 0);
  await assertMainFits(page);
});

test(
  "Learn sections and glossary preserve reading position and never call public docs in preview",
  { timeout: 45_000 },
  async (t) => {
    const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);
    const helpRequests = [];
    const attachHelpGuard = async (page) => {
      await page.context().route(/^https?:\/\//, async (request) => {
        const destination = request.request().url();
        if (!destination.startsWith(`${url}/`) || destination === `${url}/api/docs/open`) {
          helpRequests.push(destination);
          await request.abort();
        } else {
          await request.continue();
        }
      });
    };

    await runConcurrent([
      // Flow A1: Desktop navigation, DNA & genomes lesson, term reload and reading-position restore.
      withPage(browser, { viewport: { width: 1440, height: 900 }, colorScheme: "light" }, async (page) => {
        await attachHelpGuard(page);
        await page.goto(`${url}/next/`);
        const learn = page.getByRole("link", { name: "Learn", exact: true });
        await learn.click();
        await page.getByRole("heading", { name: "Understand your genome" }).waitFor();
        assert.equal(await learn.getAttribute("aria-current"), "page");
        assert.equal(await page.getByRole("link", { name: "Library", exact: true }).getAttribute("aria-current"), null);
        // #2907 A9: one shared heading, without changing the readable lesson list.
        assert.equal(await page.locator(".learn .heading h1").textContent(), "Understand your genome");
        const lessons = page.getByRole("navigation", { name: "Genomics basics lessons" });
        assert.equal(await lessons.getByRole("link").count(), 8);
        // #2907 E10: keep the introduction and ordered links, not a second ordering instruction.
        assert.equal(await page.getByText("In order, or jump to any one", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 E10 removed instruction must remain absent
        assert.equal(
          await page
            .getByText(
              "Eight short guides written for curious readers without a biology background. Start with the first, or jump to the one about the file on your screen.",
              { exact: true }
            )
            .count(),
          1
        );
        assert.deepEqual(await lessons.locator(".v2-lesson-list__n").allTextContents(), [
          "1",
          "2",
          "3",
          "4",
          "5",
          "6",
          "7",
          "8",
        ]);

        await lessons.getByRole("link", { name: /DNA & genomes/ }).click();
        await page.getByRole("heading", { name: "DNA & genomes", exact: true }).waitFor();
        await page.getByRole("img", { name: "From a cell to DNA letters" }).waitFor();
        assert.equal(await page.getByRole("img", { name: "From a cell to DNA letters" }).count(), 1);
        const backToLearn = page.getByRole("banner").getByRole("link", { name: "Learn", exact: true });
        await backToLearn.focus();
        await page.keyboard.press("Enter");
        await page.locator("h1:focus").filter({ hasText: "Understand your genome" }).waitFor();
        await page.getByRole("heading", { name: "Glossary", exact: true }).waitFor();
        await page.goBack();
        await backToLearn.and(page.locator(":focus")).waitFor();

        const variant = page.locator("#variation").getByRole("link", { name: "variant", exact: true });
        await variant.scrollIntoViewIfNeeded();
        await page.waitForFunction(() => document.querySelector("main").scrollTop > 400);
        await variant.click();
        await page.waitForFunction(() => document.activeElement?.id === "term-variant");
        assert.equal(await backToLearn.getAttribute("href"), "/next/learn");
        await page.reload();
        await page.waitForFunction(() => document.activeElement?.id === "term-variant");
        await page.goBack();
        await page.waitForFunction(() => document.activeElement?.textContent === "variant");
        await page.waitForFunction(() => document.querySelector("main").scrollTop > 400);
        await page.getByRole("main").evaluate((main) => {
          main.scrollTop = 0;
        });
        await waitForReadingPosition(page, 0);
        await page.reload();
        await page.locator("h1:focus").filter({ hasText: "DNA & genomes" }).waitFor({ timeout: 3_000 });
        await waitForReadingPosition(page, 0);
        await page.locator("#dna").getByRole("link", { name: "DNA", exact: true }).click();
        await page.waitForFunction(() => document.activeElement?.id === "term-dna");
        const glossary = page.getByRole("link", { name: "Glossary", exact: true });
        await glossary.click();
        await page.waitForFunction(() => document.activeElement?.id === "learn-glossary");
        await glossary.click();
        await page.waitForFunction(() => document.activeElement?.id === "learn-glossary");
      }),
      // Flow A2: Glossary search, BAM lesson reading position across back/forward/reload, and Open Classic link.
      withPage(browser, { viewport: { width: 1440, height: 900 }, colorScheme: "light" }, async (page) => {
        await attachHelpGuard(page);
        await page.goto(`${url}/next/learn`);
        await page.getByRole("link", { name: "Glossary", exact: true }).click();
        await page.waitForFunction(() => document.activeElement?.id === "learn-glossary");
        const search = page.getByRole("searchbox", { name: "Search the full glossary" });
        await search.fill("no term can match this text");
        await page
          .getByRole("status")
          .filter({ hasText: /try another search term/i })
          .waitFor();
        await search.fill("Binary Alignment Map");
        const bam = page.getByRole("heading", { name: "BAM · Binary Alignment Map" }); // locator-guard: dynamic — heading combines glossary abbreviation and expansion
        await bam.waitFor();
        const readLesson = bam.locator("..").getByRole("link", { name: "Read the lesson" });
        const focusedReadLesson = readLesson.and(page.locator(":focus"));
        await readLesson.click();
        await page.waitForFunction(() => document.activeElement?.id === "bam");
        const reading = page.getByRole("button", { name: "Microarray Test Companies" }).locator("..");
        assert.match(await reading.innerText(), /Microarray Test Companies\.$/);
        const filesTop = await scrollFurther(page);
        await page.goBack();
        await focusedReadLesson.waitFor();
        assert.equal(await search.inputValue(), "Binary Alignment Map");
        await search.fill("");
        await page.waitForFunction(() => document.querySelector("main").scrollTop > 0);
        await page.getByRole("main").evaluate((main) => {
          main.scrollTop = 0;
        });
        await waitForReadingPosition(page, 0);
        await page.goForward();
        await page.waitForFunction(() => document.activeElement?.id === "bam");
        await waitForReadingPosition(page, filesTop);
        await page.goBack();
        await focusedReadLesson.waitFor({ timeout: 3_000 });
        assert.equal(await search.inputValue(), "");
        await waitForReadingPosition(page, 0);
        await search.fill("Unaligned BAM");
        await page.goForward();
        await page.reload();
        await page.waitForFunction(() => document.activeElement?.id === "bam");
        await page.goBack();
        await page.waitForFunction(() => document.activeElement?.id === "learn-glossary");
        assert.equal(await search.inputValue(), "Unaligned BAM");
        await page.reload();
        await page.waitForFunction(() => document.activeElement?.id === "learn-glossary");
        assert.equal(await search.inputValue(), "");
        await page.goForward();
        await page.waitForFunction(() => document.activeElement?.id === "bam");
        await page.reload();
        await page.waitForFunction(() => document.activeElement?.id === "bam");
        await page.route(`${url}/classic/`, (request) =>
          request.fulfill({ contentType: "text/html", body: "<title>Classic</title>" })
        );
        await page.locator("#computing").getByRole("link", { name: "Open Classic" }).click();
        await page.waitForURL(`${url}/classic/`);
      }),
      // Flow B: Narrow viewport sequencing layout, late job-list refresh focus preservation, and external wiki button.
      withPage(browser, { viewport: { width: 390, height: 844 }, colorScheme: "light" }, async (page) => {
        await attachHelpGuard(page);
        await page.goto(`${url}/next/learn/sequencing`);
        await page.getByRole("heading", { name: "How sequencing works" }).waitFor();
        await assertMainFits(page);
        // Hold the job list until the definition shows: a late refresh must not remount the lesson or move focus (#2381).
        let releaseJobs;
        const jobsHeld = new Promise((resolve) => {
          releaseJobs = resolve;
        });
        const jobList = /\/v1\/jobs\?detail=1$/;
        await page.route(jobList, async (request) => {
          await jobsHeld;
          await request.continue();
        });
        try {
          await page.goto(`${url}/next/learn`);
          await page.locator("h1:focus").filter({ hasText: "Understand your genome" }).waitFor();
          const aligned = page.getByRole("link", { name: "aligned", exact: true });
          await aligned.focus();
          const tooltip = page.getByRole("tooltip");
          await tooltip.waitFor();
          releaseJobs();
          await page
            .locator('a[href="/next/jobs"]')
            .filter({ hasText: /Jobs needing attention/ })
            .waitFor({ state: "attached" });
          await page.unroute(jobList);
          assert.equal(
            await aligned.evaluate((link) => link === document.activeElement),
            true,
            "A job refresh leaves focus on the term"
          );
          assert.match(await tooltip.innerText(), /raw reads/);
          const bounds = await tooltip.boundingBox();
          assert.ok(
            bounds && bounds.x >= 0 && bounds.x + bounds.width <= 390,
            "The definition fits in a narrow viewport"
          );
          await page.keyboard.press("Escape");
          await tooltip.waitFor({ state: "hidden" });
          await page.keyboard.press("Enter");
          await page.waitForFunction(() => document.activeElement?.id === "term-align");
        } finally {
          releaseJobs();
        }

        await page.goto(`${url}/next/learn`);
        const wikiButton = page.getByRole("button", { name: "H600 Project wiki" });
        assert.equal(await wikiButton.getAttribute("href"), null);
        assert.equal(await page.locator('a[href^="https://"]').count(), 0);
        await page.evaluate(() => {
          globalThis.__openedExternal = [];
          globalThis.open = (...args) => {
            globalThis.__openedExternal.push(args);
            return null;
          };
        });
        // Synthetic click must never open the destination.
        await wikiButton.evaluate((element) => element.click());
        assert.deepEqual(await page.evaluate(() => globalThis.__openedExternal), []);
        // Trusted user click opens the validated shipped URL synchronously in preview mode.
        await wikiButton.click();
        assert.deepEqual(await page.evaluate(() => globalThis.__openedExternal), [
          ["https://h600.org/wiki/HomePage", "_blank", "noopener,noreferrer"],
        ]);
      }),
      // Flow C: Health ClinVar & try-it lessons, reading position and focus restoration.
      withPage(browser, { viewport: { width: 390, height: 844 }, colorScheme: "light" }, async (page) => {
        await attachHelpGuard(page);
        await page.goto(`${url}/next/learn/health/clinvar`);
        await page.getByRole("heading", { name: "Interpreting health findings", exact: true }).waitFor();
        // #2907 A9: the shared heading keeps the complete lesson introduction unchanged.
        assert.equal(
          await page.locator("main .heading .learn-intro").innerText(),
          "How software compares your variants against clinical records, population frequencies, effect predictors and drug-response genes."
        );
        const example = page.getByRole("link", { name: "Jump to Example: review stars and read support" });
        await example.click();
        await page.waitForFunction(() => document.activeElement?.id === "review-stars-example");
        const readingTop = await scrollFurther(page);
        await page.goBack();
        await page.waitForFunction(
          () => document.activeElement?.getAttribute("aria-label") === "Jump to Example: review stars and read support"
        );
        await page.goForward();
        await page.waitForFunction(() => document.activeElement?.id === "review-stars-example");
        await waitForReadingPosition(page, readingTop);
        const compareStars = page.getByText("Compare review stars and evidence", { exact: true });
        const fictionalRecord = page.getByText("Pathogenic · three stars · Condition A", { exact: true });
        await fictionalRecord.waitFor({ state: "hidden" });
        await compareStars.focus();
        await page.keyboard.press("Enter");
        await fictionalRecord.waitFor();
        const readSupport = page.getByRole("link", { name: "read support", exact: true });
        await readSupport.scrollIntoViewIfNeeded();
        const linkTop = await readSupport.evaluate((link) => link.getBoundingClientRect().top);
        await readSupport.click();
        await page.waitForFunction(() => document.activeElement?.id === "read-support-example");
        await page.goBack();
        await readSupport.and(page.locator(":focus")).waitFor();
        const returnedTop = await readSupport.evaluate((link) => link.getBoundingClientRect().top);
        assert.ok(
          Math.abs(returnedTop - linkTop) <= 2,
          `Back should return the focused link to y=${linkTop}, not y=${returnedTop}`
        );
        assert.equal(await fictionalRecord.isVisible(), true);
        await page.goForward();
        await page.waitForFunction(() => document.activeElement?.id === "read-support-example");
        await page.getByText("Compare read patterns", { exact: true }).click();
        await page.getByText("Only one strand", { exact: true }).waitFor();
        await page.getByRole("link", { name: "Variant table", exact: true }).click();
        await page.getByRole("heading", { level: 1, name: "Annotate variants", exact: true }).waitFor();
        assert.equal(
          await page
            .getByRole("navigation", { name: "Choose what to do" })
            .getByRole("link", { name: "Variant table", exact: true })
            .getAttribute("aria-current"),
          "page"
        );
        await page.goBack();
        await page.waitForFunction(() => document.activeElement?.textContent === "Variant table");
        const introVcf = page.locator("main header").getByRole("link", { name: "VCF", exact: true });
        await introVcf.click();
        await page.waitForFunction(() => document.activeElement?.id === "term-vcf");
        await page.goBack();
        await introVcf.and(page.locator(":focus")).waitFor();

        await page.goto(`${url}/next/learn/health/try-it`);
        await page.locator("#try-it").getByRole("link", { name: "ClinVar lookup" }).click();
        await page.getByRole("heading", { level: 1, name: "Annotate variants", exact: true }).waitFor();
        assert.equal(
          await page
            .getByRole("navigation", { name: "Choose what to do" })
            .getByRole("link", { name: "ClinVar", exact: true })
            .getAttribute("aria-current"),
          "page"
        );
      }),
    ]);
    assert.deepEqual(helpRequests, []);
  }
);

async function scrollFurther(page) {
  const { before, after } = await page.getByRole("main").evaluate(async (main) => {
    const before = main.scrollTop;
    main.scrollTop += 420;
    await new Promise((resolve) => globalThis.requestAnimationFrame(resolve));
    return { before, after: main.scrollTop };
  });
  assert.ok(after > before + 300, "The lesson can scroll beyond its anchor");
  return after;
}

async function waitForReadingPosition(page, top) {
  await page.waitForFunction((expected) => Math.abs(document.querySelector("main").scrollTop - expected) <= 2, top, {
    timeout: 3_000,
  });
}

test(
  "Tool help links to the relevant Learn section and the pileup can be focused directly",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    await page.goto(`${url}/next/task/annotate`);
    const help = page.getByText("What is this for?", { exact: true });
    const lesson = page.getByRole("link", { name: "Read the lesson", exact: true });
    await help.waitFor();
    await lesson.waitFor({ state: "hidden" });
    await help.press("Enter");
    await lesson.click();
    await page
      .locator("#clinvar:focus")
      .getByRole("heading", { name: "Reading ClinVar entries and review stars" })
      .waitFor();

    await page.goto(`${url}/next/learn/sequencing/diagram-read-pileup`);
    const figure = page.locator("#diagram-read-pileup");
    await figure.and(page.locator(":focus")).waitFor();
    const inView = await figure.evaluate((element) => {
      const y = element.getBoundingClientRect().top - element.closest("main").getBoundingClientRect().top;
      return y >= 20 && y <= 32;
    });
    assert.ok(inView, "The pileup opens just below the top of the reading pane");
  }
);

test("Learn genotype support responds to keyboard sliders offline and fits mobile", async (t) => {
  const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  const externalRequests = [];
  await page.route(/^https?:\/\//, async (route) => {
    if (new URL(route.request().url()).origin !== new URL(url).origin) {
      externalRequests.push(route.request().url());
      await route.abort();
    } else await route.continue();
  });
  await page.goto(`${url}/next/learn/variants`);
  const diagram = page.locator('[data-diagram="genotype-support"]');
  const reference = diagram.getByRole("slider", { name: "Reference A reads" });
  const alternate = diagram.getByRole("slider", { name: "Alternate G reads" });
  const state = diagram.getByRole("status");
  await state.getByText("0/1", { exact: true }).waitFor();
  await reference.focus();
  await page.keyboard.press("Home");
  await alternate.focus();
  await page.keyboard.press("Home");
  await state.getByText("./.", { exact: true }).waitFor();
  await page.keyboard.press("ArrowRight");
  await state.getByText("No call: fewer than two reads.", { exact: true }).waitFor();
  await state.getByText("A: 0 reads; G: 1 read; total: 1.", { exact: true }).waitFor();
  await page.keyboard.press("End");
  await state.getByText("1/1", { exact: true }).waitFor();
  await reference.focus();
  await page.keyboard.press("End");
  await state.getByText("0/1", { exact: true }).waitFor();
  await alternate.focus();
  await page.keyboard.press("Home");
  await state.getByText("0/0", { exact: true }).waitFor();
  assert.match(await state.innerText(), /A: 12 reads; G: 0 reads; total: 12/);
  for (const colorScheme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme });
    await assertMainFits(page);
    await diagram.screenshot({ path: `../../out/2780/genotype-${colorScheme}.png` });
  }
  assert.deepEqual(externalRequests, []);
});

test("Learn depth and breadth presets respond to keyboard offline and fit mobile", async (t) => {
  const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const externalRequests = [];
  await page.route(/^https?:\/\//, async (route) => {
    if (new URL(route.request().url()).origin !== new URL(url).origin) {
      externalRequests.push(route.request().url());
      await route.abort();
    } else await route.continue();
  });
  await page.goto(`${url}/next/learn/sequencing`);
  const diagram = page.locator('[data-diagram="coverage-breadth"]');
  const state = diagram.getByRole("status");
  await state.getByText(/Illustrative genome-wide breadth.*98%/).waitFor();
  for (const [label, breadth, description] of [
    ["30× exome", 2, /over those targets, not the whole genome/],
    ["2× low-pass WGS", 85, /Some positions have no reads/],
    ["30× WGS", 98, /30 reads across the genome/],
  ]) {
    const button = diagram.getByRole("button", { name: label, exact: true }); // locator-guard: dynamic — preset labels are checked against the catalogue
    await button.focus();
    await page.keyboard.press("Enter");
    await state.getByText(description).waitFor();
    assert.match(await state.innerText(), new RegExp(`${breadth}%`));
    assert.equal(await button.getAttribute("aria-pressed"), "true");
    assert.ok((await button.boundingBox()).height >= 44);
    assert.equal(await diagram.locator('button[aria-pressed="true"]').count(), 1);
    assert.equal(await diagram.locator(".bars > span").count(), 24);
    await assertMainFits(page);
  }
  for (const colorScheme of ["light", "dark"]) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ colorScheme });
    await diagram.getByRole("button", { name: "30× exome", exact: true }).click();
    await assertMainFits(page);
    await diagram.screenshot({ path: `../../out/2780/coverage-${colorScheme}.png` });
  }
  assert.deepEqual(externalRequests, []);
});

test("Learn allele and sequence-change diagrams respond to keyboard and touch-size targets at desktop and 390px", async (t) => {
  const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);
  for (const viewport of [
    { width: 1440, height: 900 },
    { width: 390, height: 844 },
  ]) {
    const phone = viewport.width < 600;
    await withPage(
      browser,
      { viewport, hasTouch: phone, reducedMotion: phone ? "reduce" : "no-preference" },
      async (page) => {
        const externalRequests = [];
        await page.route(/^https?:\/\//, async (route) => {
          if (new URL(route.request().url()).origin !== new URL(url).origin) {
            externalRequests.push(route.request().url());
            await route.abort();
          } else await route.continue();
        });
        await page.goto(`${url}/next/learn/variants/genotype`);
        const alleles = page.locator('[data-diagram="allele-genotype"]');
        const alleleState = alleles.getByRole("status");
        await alleleState.getByText("0/1", { exact: true }).waitFor();
        assert.match(
          await alleles.locator("figcaption").innerText(),
          /With an unphased genotype, 0\/1 and 1\/0 mean the same thing: one A and one G\. This example displays 0\/1 whichever copy carries G\./
        );
        assert.match(await alleles.locator("figcaption").innerText(), /a missing genotype \(\.\/\.\) is not A\/A/);
        const firstCopy = alleles.getByRole("group", { name: "Copy 1" });
        const secondCopy = alleles.getByRole("group", { name: "Copy 2" });
        await firstCopy.getByRole("button", { name: "G, alternate (1)" }).focus();
        await page.keyboard.press("Enter");
        await alleleState.getByText("1/1", { exact: true }).waitFor();
        await alleleState.getByText("Homozygous alternate (G/G): both copies carry G.").waitFor();
        const referenceOnSecondCopy = secondCopy.getByRole("button", { name: "A, reference (0)" });
        if (phone) await referenceOnSecondCopy.tap();
        else await referenceOnSecondCopy.click();
        await alleleState.getByText("0/1", { exact: true }).waitFor();
        assert.equal(await alleles.locator('button[aria-pressed="true"]').count(), 2);
        for (const button of await alleles.getByRole("button").all()) {
          assert.ok((await button.boundingBox()).height >= 44, "allele buttons are at least 44px tall");
        }

        const changes = page.locator('[data-diagram="sequence-change"]');
        const changeState = changes.getByRole("status");
        assert.match(
          await changes.locator("figcaption").innerText(),
          /For the insertion and deletion shown here, REF and ALT include the base immediately before the change\./
        );
        // Capture at creation: a later snapshot could miss a completed 220ms animation.
        const alignmentDurations = await changes.evaluateHandle((element) => {
          const durations = [];
          const animate = globalThis.Element.prototype.animate;
          globalThis.Element.prototype.animate = function (keyframes, options) {
            if (element.contains(this) && this.closest(".alignment")) {
              durations.push(typeof options === "number" ? options : (options?.duration ?? 0));
            }
            return animate.call(this, keyframes, options);
          };
          return durations;
        });
        await changeState.getByText("As a VCF record: POS 2, REF C, ALT G.").waitFor();
        for (const [label, record, referenceRow, changedRow] of [
          ["Insertion", "POS 2, REF C, ALT CG", "AC-T", "ACGT"],
          ["Deletion", "POS 1, REF AC, ALT A", "ACT", "A-T"],
          ["SNV", "POS 2, REF C, ALT G", "ACT", "AGT"],
        ]) {
          const button = changes.getByRole("button", { name: label, exact: true }); // locator-guard: dynamic — change labels are checked against the catalogue
          await button.focus();
          await page.keyboard.press("Enter");
          await changeState.getByText(`As a VCF record: ${record}.`).waitFor();
          assert.equal(await button.getAttribute("aria-pressed"), "true");
          assert.ok((await button.boundingBox()).height >= 44);
          const rows = await changes
            .locator(".bases")
            .evaluateAll((elements) => elements.map((element) => element.textContent.replace(/\s+/g, "")));
          assert.deepEqual(rows, [referenceRow, changedRow]);
        }
        await assertMainFits(page);
        const width = viewport.width;
        await alleles.screenshot({ path: `../../out/learn-diag/allele-genotype-${width}.png` });
        await changes.getByRole("button", { name: "Insertion", exact: true }).click();
        await changes.evaluate((element) =>
          Promise.all(element.getAnimations({ subtree: true }).map((animation) => animation.finished))
        );
        const durations = await alignmentDurations.jsonValue();
        await alignmentDurations.dispose();
        if (phone) {
          assert.deepEqual(
            durations.filter((duration) => duration > 0),
            [],
            "reduced motion must not run any positive-duration alignment animation"
          );
        } else {
          assert.ok(
            durations.some((duration) => duration > 0),
            "without reduced motion, switching changes runs an alignment animation"
          );
        }
        await changes.screenshot({ path: `../../out/learn-diag/sequence-change-${width}.png` });
        assert.deepEqual(externalRequests, []);
      }
    );
  }
});
