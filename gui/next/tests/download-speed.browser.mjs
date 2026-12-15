import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function openBrowser(t) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light", locale: "en-US" });
  return { page, url };
}

test(
  "download job cards and detail views show live network speed and omit it when absent, zero or stale",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    page.setDefaultTimeout(15_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell";
    });

    const created = "2026-12-15T00:00:00Z";
    const fastDownload = {
      id: "dl-fast",
      op: "ref/library",
      lane: "download",
      kind: "job",
      status: "running",
      created,
      started: created,
      reference_download: { code: "hs38", library: "human" },
      progress: {
        stage: "download",
        step: "download:hs38.fa.gz",
        fraction: 0.25,
        fraction_scope: "step",
        bytes_done: 250_000_000,
        bytes_total: 1_000_000_000,
        bytes_per_second: 42_300_000,
        eta_s: 18,
      },
    };
    const zeroSpeedDownload = {
      id: "dl-zero",
      op: "example-genome/download",
      lane: "download",
      kind: "job",
      status: "running",
      created: "2026-12-15T00:00:01Z",
      started: "2026-12-15T00:00:01Z",
      progress: {
        stage: "download",
        step: "download:sample.cram",
        bytes_done: 1_000_000,
        bytes_total: 5_000_000,
        bytes_per_second: 0,
      },
    };
    const noSpeedDownload = {
      id: "dl-absent",
      op: "ref/clinvar",
      lane: "download",
      kind: "job",
      status: "running",
      created: "2026-12-15T00:00:02Z",
      started: "2026-12-15T00:00:02Z",
      progress: {
        stage: "download",
        step: "download:clinvar.vcf.gz",
        bytes_done: 500_000,
        bytes_total: 2_000_000,
      },
    };
    const jobs = [fastDownload, zeroSpeedDownload, noSpeedDownload];
    let disconnectList = false;

    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" } } })
    );
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { people: [], unassigned: [] } })
    );
    await page.route("**/api/next/jobs?*", (route) => {
      if (disconnectList) return route.abort();
      return route.fulfill({ json: { jobs } });
    });
    await page.route("**/api/next/jobs/*/events", (route) =>
      route.fulfill({
        status: 200,
        headers: { "content-type": "text/event-stream" },
        body: ": keepalive\n\n",
      })
    );
    await page.route("**/api/next/jobs/dl-fast?*", (route) => route.fulfill({ json: fastDownload }));
    await page.route("**/api/next/jobs/dl-fast/log*", (route) =>
      route.fulfill({ status: 200, headers: { "content-type": "text/plain" }, body: "" })
    );

    await page.goto(`${url}/next/jobs`);
    const downloads = page.getByRole("region", { name: "Downloads", exact: true });
    await downloads.waitFor();

    const fastCard = downloads.getByRole("article", { name: /hs38/ });
    await fastCard.getByText("250 MB of 1 GB transferred", { exact: false }).waitFor();
    await fastCard.getByText("42.3 MB/s", { exact: true }).waitFor();

    // Absent or zero speed must never render a rate.
    const zeroCard = downloads.getByRole("article", { name: /example genome/i });
    await zeroCard.getByText("1 MB of 5 MB transferred", { exact: false }).waitFor();
    assert.equal(await zeroCard.getByText(/\/s\b/).count(), 0);

    const absentCard = downloads.getByRole("article", { name: /ClinVar/i });
    await absentCard.getByText("500 kB of 2 MB transferred", { exact: false }).waitFor();
    assert.equal(await absentCard.getByText(/\/s\b/).count(), 0);

    // When disconnected (stale), JobCard omits the live transfer speed.
    disconnectList = true;
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await page.getByText("Lost the connection to WGS Extract").waitFor();
    assert.equal(await fastCard.getByText("42.3 MB/s").count(), 0);

    // JobResult detail view shows transferred bytes and live speed when connected.
    disconnectList = false;
    await page.goto(`${url}/next/jobs/dl-fast`);
    await page.getByText("250 MB of 1 GB transferred · 42.3 MB/s", { exact: false }).waitFor();
  }
);
