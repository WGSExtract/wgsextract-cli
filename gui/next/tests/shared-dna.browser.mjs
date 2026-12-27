import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const file = (id, name, kind) => ({
  id,
  name,
  path: `/fixture/${name}`,
  location: `/fixture/${name}`,
  kind,
  size_bytes: 1000,
  status: "ready",
});
const people = [
  {
    id: "morgan",
    name: "Morgan Finch",
    files: [
      file("morgan-chip", "morgan.txt", "RAW"),
      { ...file("morgan-reads", "morgan.cram", "CRAM"), readiness: { index: "present" } },
    ],
  },
  { id: "taylor", name: "Taylor Reed", files: [file("taylor-chip", "taylor.txt", "RAW")] },
  { id: "casey", name: "Casey Fern", files: [file("casey-calls", "casey.vcf.gz", "VCF")] },
];
// GRCh37 autosome lengths.
const lengths = [
  249250621, 243199373, 198022430, 191154276, 180915260, 171115067, 159138663, 146364022, 141213431, 135534747,
  135006516, 133851895, 115169878, 107349540, 102531392, 90354753, 81195210, 78077248, 59128983, 63025520, 48129895,
  51304566,
];
// Two segments on every odd chromosome but 21, which had too few markers to compare.
const rows = lengths.flatMap((length, index) => {
  if (index % 2 || index === 20) return [];
  return [
    [0.05, 0.3],
    [0.6, 0.95],
  ].map(([from, to]) => {
    const start = Math.floor(from * length) + 1;
    const end = Math.floor(to * length);
    const mb = (end - start + 1) / 1e6;
    return [index + 1, start, end, mb, 500, 1000, 3, mb * 1.2].join("\t");
  });
});
const total = (column) => rows.reduce((sum, row) => sum + Number(row.split("\t")[column]), 0);
const summary = {
  segment_total_mb: total(3),
  segment_total_cm: total(7),
  cm_model: "linear",
  build: "hg19",
  chromosome_lengths: Object.fromEntries(lengths.map((length, index) => [String(index + 1), length])),
  segments: rows.length,
  full_matches: 310000,
  half_matches: 98000,
  mismatches: 5000,
  unknown_sites: 1234,
  chromato_style: {
    per_chromosome_mb: Object.fromEntries(lengths.map((_, index) => [String(index + 1), index === 20 ? null : 50])),
    total_mb: 1050,
  },
  thresholds: { min_snps: 100, min_mb: 6, min_cm: null, block_size: 600000, max_gap: 600000 },
  inputs: [
    { input: "/fixture/morgan.txt", type: "microarray" },
    { input: "/elsewhere/cousin.txt", type: "microarray" },
  ],
};
const table = ["chromosome\tstart\tend\tlength_mb\tfull\thalf\tmismatch\tlength_cm", ...rows].join("\n");
const job = {
  id: "saved-shared-dna",
  op: "qc/segments",
  kind: "job",
  status: "succeeded",
  created: "2026-12-26T15:02:00Z",
  finished: "2026-12-26T15:04:00Z",
  inputs: { paths: ["/fixture/morgan.txt", "/elsewhere/cousin.txt"] },
  result: {
    metrics: {
      segments: rows.length,
      segment_total_cm: summary.segment_total_cm,
      segment_total_mb: summary.segment_total_mb,
    },
    outputs: [{ path: "/fixture/segments_1/segments.tsv", role: "segments", kind: "tsv" }],
  },
};
const nullable = (type, extra = {}) => ({ type: [type, "null"], ...extra });
const operation = {
  summary: "Fixture operation",
  certification: "Tested",
  command: "fixture",
  op: "qc/segments",
  kind: "job",
  params: {
    required: ["input", "input2"],
    properties: {
      input: { type: "string", format: "path" },
      input2: { type: "string", format: "path" },
      sites: nullable("string", { format: "path" }),
      outdir: nullable("string", { format: "path" }),
      min_snps: { type: "integer", default: 100 },
      min_mb: nullable("number"),
      min_cm: nullable("number"),
    },
  },
};

async function openDesktop(t, { jobs = [job], saved = { segments: table, summary } } = {}) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({
    viewport: { width: 1440, height: 1000 },
    colorScheme: "light",
    locale: "en-US",
  });
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "shared-dna-test";
  });
  await page.route(/\/v1\/library(\?|$)/, (route) => route.fulfill({ json: { people, unassigned: [] } }));
  await page.route(/\/api\/next\/jobs(?:\?.*)?$/, (route) => route.fulfill({ json: { jobs } }));
  for (const entry of jobs) {
    await page.route(`**/api/next/jobs/${entry.id}?connect=1`, (route) => route.fulfill({ json: entry }));
    await page.route(`**/api/next/jobs/${entry.id}/outputs`, (route) => route.fulfill({ json: { files: [] } }));
    await page.route(`**/api/next/jobs/${entry.id}/segments`, (route) => route.fulfill({ json: saved }));
  }
  return { page, url };
}

test(
  "#2163: a shared DNA result shows totals with their cM method, each chromosome and the segment table",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openDesktop(t);
    await page.goto(`${url}/next/people/${slugFor("morgan")}`);
    const card = page.getByRole("listitem").filter({ hasText: "Shared DNA segments" });
    await card.getByText(/^About [\d,.]+ cM shared · 20 segments/).waitFor();
    await card.getByRole("link", { name: "View result" }).click();

    const result = page.getByRole("region", { name: "Shared DNA", exact: true });
    const compared = result.getByRole("list", { name: "Compared files" }).getByRole("listitem");
    await compared.nth(0).getByText("Morgan Finch").waitFor(); // locator-guard: dynamic — fixture person name
    await compared.nth(1).getByText("cousin.txt").waitFor(); // locator-guard: dynamic — fixture filename
    const facts = result.locator(".facts");
    const cm = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 }).format(summary.segment_total_cm);
    await facts.getByText(`${cm} cM Linear estimate`).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    await facts.getByText("413,000 1,234 more had no usable call").waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    await facts.getByText("In Mb, not cM; not Chromato’s own output").waitFor();
    await result.getByText(/Segments of 6 to 8 Mb can still be chance matches/).waitFor();

    const chart = result.getByRole("img", { name: "Shared segments on each chromosome" });
    await chart.waitFor();
    assert.equal(await chart.getAttribute("data-layout"), "vertical");
    assert.equal(await chart.locator("rect.shared").count(), 20);
    assert.equal(await chart.locator("rect.skipped").count(), 1);
    assert.match(
      await chart.locator("rect.shared title").first().textContent(),
      /^Chromosome 1, 12\.5–74\.8 Mb: 74\.8 cM$/
    );
    await result.getByText("Totals for each chromosome").click();
    const totals = result.getByRole("table", { name: "Shared segments on each chromosome" });
    assert.equal(await totals.getByRole("row").count(), 23);
    await totals.getByRole("row", { name: "21 Not compared" }).waitFor();
    await totals.getByRole("row", { name: "2 0 0 0", exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count

    const segments = result.getByRole("table", { name: "Shared segments, longest first" });
    assert.equal(await segments.getByRole("row").count(), 13);
    await segments.getByRole("columnheader", { name: "Positions" }).waitFor();
    await result.getByRole("button", { name: "Show all 20 segments" }).click();
    assert.equal(await segments.getByRole("row").count(), 21);

    await result.getByRole("radio", { name: "Horizontal" }).check({ force: true });
    await result.locator('svg[data-layout="horizontal"]').waitFor();
    await result.getByRole("radio", { name: "Vertical" }).check({ force: true });
    await result.locator('svg[data-layout="vertical"]').waitFor();
    await assertMainFits(page);

    const chromium = page.context().browser().browserType().name() === "chromium";
    const snapshots = fileURLToPath(new URL("../../../out/shared-dna/", import.meta.url));
    if (chromium) await mkdir(snapshots, { recursive: true });
    for (const [width, height] of [
      [1440, 1000],
      [390, 844],
    ]) {
      await page.setViewportSize({ width, height });
      await result.locator(`svg[data-layout="${width > 600 ? "vertical" : "horizontal"}"]`).waitFor();
      await assertMainFits(page);
      for (const colorScheme of chromium ? ["light", "dark"] : []) {
        await page.emulateMedia({ colorScheme });
        await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, colorScheme);
        await result.screenshot({ path: `${snapshots}/${width}-${colorScheme}.png`, animations: "disabled" });
      }
    }
    // Too narrow for 22 columns: one row per chromosome, no sideways scrolling, fewer table columns.
    await result.getByText("The screen is too narrow for the vertical layout.").waitFor();
    assert.equal(await segments.getByRole("columnheader", { name: "Positions" }).count(), 0);
    const plot = await result.locator(".plot").evaluate((node) => node.scrollWidth <= node.clientWidth);
    assert.ok(plot, "the chart is drawn at the width available");
  }
);

test("#2163: an unreadable shared DNA result points to its saved files", { timeout: 30_000 }, async (t) => {
  const { page, url } = await openDesktop(t, { saved: {} });
  await page.goto(`${url}/next/jobs/${job.id}`);
  const result = page.getByRole("region", { name: "Shared DNA", exact: true });
  await result.getByText(/The comparison can’t be shown here/).waitFor();
  assert.equal(await result.getByRole("img").count(), 0);
});

test(
  "#2163: Compare with a relative's file starts from the person page and accepts a file outside the Library",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openDesktop(t, { jobs: [] });
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [{ op: "qc/segments", kind: "job" }] } }));
    const launched = [];
    await page.route("**/v1/ops/qc/segments*", (route) => {
      if (route.request().method() !== "POST") return route.fulfill({ json: operation });
      launched.push(route.request().postDataJSON());
      return route.fulfill({ status: 202, json: { id: job.id } });
    });
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ready: true, steps: [], diagnostics: [], uncertainty: [] } })
    );
    await page.route(`**/api/next/jobs/${job.id}?connect=1`, (route) => route.fulfill({ json: job }));

    await page.goto(`${url}/next/people/${slugFor("morgan")}`);
    await page.getByRole("link", { name: "Compare with a relative’s file" }).click();
    await page.getByRole("heading", { level: 1, name: "Shared DNA segments" }).waitFor();
    const sources = page.getByRole("region", { name: "People to compare" });
    const first = sources.getByRole("combobox", { name: "First person" });
    const second = sources.getByRole("combobox", { name: "Second person" });
    assert.equal(await first.inputValue(), "morgan-chip");
    assert.deepEqual(await second.locator("option").allTextContents(), [
      "Choose a file from the Library",
      "Morgan Finch · morgan.txt",
      "Taylor Reed · taylor.txt",
      "Casey Fern · casey.vcf.gz",
    ]);

    const compare = page.getByRole("button", { name: "Compare", exact: true });
    await second.selectOption("casey-calls");
    await page.getByRole("button", { name: /^(?:Check inputs|Recheck)$/ }).click();
    await page
      .getByText(/Choose a marker panel/)
      .first()
      .waitFor();
    assert.ok(await compare.isDisabled());

    await sources.getByText("Use a file that isn’t in the Library").nth(1).click();
    await sources
      .getByText(/It isn’t added to the Library/)
      .nth(1)
      .waitFor();
    // The field stays open while a path is typed one character at a time.
    const path = sources.getByRole("textbox", { name: "Second person’s file path" });
    await path.fill("");
    await path.pressSequentially("/elsewhere/cousin.txt");
    await page.waitForFunction(() => !globalThis.document.querySelector('.actions [data-kind="primary"]').disabled);
    await page.setViewportSize({ width: 390, height: 844 });
    await assertMainFits(page);
    await compare.click();
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByText(/cM shared · 20 segments/)
      .waitFor();
    assert.equal(launched.length, 1);
    const params = launched[0].params ?? launched[0];
    assert.equal(params.input, "/fixture/morgan.txt");
    assert.equal(params.input2, "/elsewhere/cousin.txt");
    assert.ok(!params.sites);
  }
);

test("#2163: a relatedness pair links to its shared DNA comparison", { timeout: 30_000 }, async (t) => {
  const relate = {
    ...job,
    id: "saved-relate",
    op: "ancestry/relate",
    inputs: { paths: ["/fixture/morgan.cram", "/fixture/taylor.txt"] },
    result: { metrics: { samples: 2, pairs: 1 }, outputs: [] },
  };
  const { page, url } = await openDesktop(t, { jobs: [relate] });
  await page.route(`**/api/next/jobs/${relate.id}/relatedness`, (route) =>
    route.fulfill({
      json: {
        pairs: "sample_a\tsample_b\trelatedness\trelationship\nM\tT\t0.12\tthird-degree",
        samples: "sample\tinput\nM\t/fixture/morgan.cram\nT\t/fixture/taylor.txt",
      },
    })
  );
  await page.goto(`${url}/next/jobs/${relate.id}`);
  const link = page.getByRole("link", { name: "Compare DNA segments: Morgan Finch and Taylor Reed" });
  const target = new URL(await link.getAttribute("href"), url);
  assert.equal(target.pathname, "/next/task/shared-dna");
  assert.equal(target.searchParams.getAll("source").length, 2);
});
