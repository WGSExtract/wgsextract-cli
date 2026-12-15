import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const fixtureLibrary = {
  people: [
    {
      id: "byron-1",
      name: "Byron",
      files: [
        {
          id: "byron-cram",
          name: "byron.cram",
          path: "/data/byron.cram",
          tag: "CRAM",
          build: "hg38",
          ref: "hs38DH",
          depth: 32.4,
          size_gb: 18.2,
          status: "ready",
        },
        {
          id: "byron-vcf",
          name: "byron_calls.vcf.gz",
          path: "/data/byron_calls.vcf.gz",
          tag: "VCF",
          build: "hg38",
          sex: "male",
          size_gb: 1.4,
          status: "ready",
        },
      ],
    },
    {
      id: "ken-2",
      name: "Ken McDonald",
      files: [
        {
          id: "ken-cram",
          name: "person-aligned.cram",
          path: "/data/person-aligned.cram",
          tag: "CRAM",
          build: "hg19",
          depth: 28.5,
          size_gb: 16.0,
          status: "ready",
        },
        {
          id: "ken-vcf",
          name: "ken_hg19.vcf.gz",
          path: "/data/ken_hg19.vcf.gz",
          tag: "VCF",
          build: "GRCh37",
          size_gb: 1.1,
          status: "ready",
        },
        {
          id: "ken-unsorted",
          name: "ken_unsorted.bam",
          path: "/data/ken_unsorted.bam",
          tag: "BAM",
          build: "hg38",
          size_gb: 22.0,
          status: "needs_fix",
          readiness: { coordinate_sorted: false },
        },
      ],
    },
    {
      id: "ladan-3",
      name: "Ladan",
      files: [
        {
          id: "ladan-fastq",
          name: "ladan_R1.fastq.gz",
          path: "/data/ladan_R1.fastq.gz",
          tag: "FASTQ",
          size_gb: 25.0,
          status: "ready",
        },
      ],
    },
  ],
  unassigned: [
    {
      id: "orphan-dfasta",
      name: "unassigned_t2t.dfna.gz",
      path: "/data/unassigned_t2t.dfna.gz",
      tag: "dFASTA",
      build: "t2t",
      size_gb: 0.9,
      status: "ready",
    },
  ],
};

test(
  "task library source picker selects a person & file from /next/task/microarray and switches smoothly between people",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: fixtureLibrary }));
    await page.route(`${url}/v1/estimate*`, (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], output_bytes: 5_000_000, disk: [] } })
    );

    // 1. Visiting /next/task/microarray (no person in URL) shows Choose from Library…
    await page.goto(`${url}/next/task/microarray`);
    const sourceRegion = page.getByRole("region", { name: "Source file" });
    const chooseBtn = sourceRegion.getByRole("button", { name: "Choose from Library…" });
    await chooseBtn.waitFor();
    await chooseBtn.click();

    const dialog = page.getByRole("dialog", { name: "Choose a person and file" });
    await dialog.waitFor();
    const search = dialog.getByRole("searchbox", {
      name: "Filter by person, file name, format or reference build",
    });
    await search.fill("byron cram");
    const byronChoice = dialog.getByRole("button", { name: /byron\.cram/ });
    await byronChoice.waitFor();
    assert.equal(await dialog.getByRole("button", { name: /person-aligned\.cram/ }).count(), 0);
    await byronChoice.click();

    // Selecting Byron -> byron.cram navigates to Byron's canonical task route & prefills cleanly.
    await page.getByRole("heading", { name: "Microarray files for Byron" }).waitFor(); // locator-guard: dynamic — fixture person name
    assert.match(
      page.url(),
      new RegExp(`/next/task/microarray/byron-${slugFor("byron-1")}/byron-cram-${slugFor("byron-cram")}`)
    );
    await sourceRegion.getByText("byron.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

    // 2. Clicking Change person or file… opens dialog with Byron highlighted at top, can show unavailable files, and switches to Ken McDonald.
    const changeBtn = sourceRegion.getByRole("button", { name: "Change person or file…" });
    await changeBtn.click();
    await dialog.waitFor();

    // Escape closes dialog and restores focus to opener.
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    assert.equal(await changeBtn.evaluate((el) => document.activeElement === el), true);

    await changeBtn.click();
    await dialog.waitFor();
    const showUnavailable = dialog.getByRole("checkbox", { name: /Show unavailable files/ });
    await showUnavailable.check();
    const disabledUnsorted = dialog.getByRole("button", { name: /ken_unsorted\.bam/ });
    await disabledUnsorted.waitFor();
    assert.equal(await disabledUnsorted.isDisabled(), true);

    // Pick Ken McDonald's ready alignment -> switches heading, summary, and route smoothly.
    await dialog.getByRole("button", { name: /person-aligned\.cram/ }).click();
    await page.getByRole("heading", { name: "Microarray files for Ken McDonald" }).waitFor(); // locator-guard: dynamic — fixture person name
    assert.match(
      page.url(),
      new RegExp(`/next/task/microarray/ken-mcdonald-${slugFor("ken-2")}/person-aligned-cram-${slugFor("ken-cram")}`)
    );
    await sourceRegion.getByText("person-aligned.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

    // Check narrow mobile viewport has zero horizontal overflow.
    await page.setViewportSize({ width: 390, height: 844 });
    await assertMainFits(page);
  }
);

test(
  "ToolForm PathPicker exposes From Library… and auto-selects reference build on /next/task/pgs/<person>",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const pgsOp = {
      op: "health/pgs",
      kind: "job",
      params: {
        properties: {
          input: { type: "string", format: "path" },
          build: { type: "string", enum: ["GRCh37", "GRCh38"] },
          trait: { type: "string" },
        },
        required: ["input", "build"],
      },
    };
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: fixtureLibrary }));
    await page.route(`${url}/v1/ops`, (route) => route.fulfill({ json: { ops: [pgsOp] } }));
    await page.route(`${url}/v1/ops/health/pgs`, (route) => route.fulfill({ json: pgsOp }));
    await page.route(`${url}/v1/system`, (route) => route.fulfill({ json: { logical_cpus: 4 } }));
    await page.route(`${url}/v1/estimate*`, (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));

    // Arriving at /next/task/pgs/<byron> auto-prefills Byron's GRCh38 VCF and auto-selects GRCh38.
    await page.goto(`${url}/next/task/pgs/${slugFor("byron-1")}`);
    const buildGroup = page.getByRole("group", { name: "Reference build" });
    const grch38Radio = buildGroup.getByRole("radio", { name: "GRCh38", exact: true });
    const grch37Radio = buildGroup.getByRole("radio", { name: "GRCh37", exact: true });
    await grch38Radio.waitFor();
    assert.equal(await grch38Radio.isChecked(), true);

    // Open source options, click From Library… on PathPicker, and choose Ken's GRCh37 VCF.
    const sourceSection = page.getByRole("region", { name: "Source" });
    await sourceSection.getByRole("button", { name: "Change" }).click();
    await sourceSection.getByRole("button", { name: /From Library/ }).click();

    const dialog = page.getByRole("dialog", { name: /Choose/ });
    await dialog.waitFor();
    await dialog.getByRole("button", { name: /ken_hg19\.vcf\.gz/ }).click();

    // Path is populated AND Reference build updates automatically to GRCh37.
    assert.equal(await sourceSection.getByRole("textbox").inputValue(), "/data/ken_hg19.vcf.gz");
    assert.equal(await grch37Radio.isChecked(), true);

    // Manually overriding build to GRCh38 is preserved when changing another field.
    await buildGroup.getByText("GRCh38", { exact: true }).click();
    await page.getByLabel("Trait", { exact: true }).selectOption("height"); // locator-guard: dynamic — PGS recipe field label
    assert.equal(await grch38Radio.isChecked(), true);

    // Switching person from the TaskPage header updates route, person identity, and auto-selected build cleanly.
    await page.getByRole("button", { name: "Change person or file…" }).click();
    const headerDialog = page.getByRole("dialog", { name: "Choose a person and file" });
    await headerDialog.waitFor();
    await headerDialog.getByRole("button", { name: /ken_hg19\.vcf\.gz/ }).click();
    await page.waitForURL(
      new RegExp(`/next/task/pgs/ken-mcdonald-${slugFor("ken-2")}/ken-hg19-vcf-gz-${slugFor("ken-vcf")}`)
    );
    await grch37Radio.waitFor();
    assert.equal(await grch37Radio.isChecked(), true);
  }
);
