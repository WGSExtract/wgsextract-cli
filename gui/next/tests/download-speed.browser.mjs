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
  "download job cards, detail views and library rows show live speed and hide it when absent, zero, stale or polling fails",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    page.setDefaultTimeout(15_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell";
    });

    const created = "2026-12-15T00:00:00Z";
    const fastDownload = {
      id: "dl-fast",
      op: "ref/get",
      lane: "download",
      kind: "job",
      status: "running",
      created,
      started: created,
      reference_download: { code: "hs38", library: "human" },
      progress: {
        stage: "download",
        step: "download:hs38.fa.gz",
        message: "hs38.fa.gz",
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
      op: "library/examples/get",
      params: { download: true },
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
      op: "data/get",
      recipe_selector: "clinvar",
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
    const personDownload = {
      id: "dl-person",
      op: "reads/realign",
      kind: "job",
      status: "running",
      created: "2026-12-15T00:00:03Z",
      started: "2026-12-15T00:00:03Z",
      inputs: { paths: ["/genomes/ada.cram"] },
      origin: { surface: "person", people: ["ada"] },
      progress: {
        stage: "download",
        message: "hs38.fa.gz",
        fraction: 0.4,
        fraction_scope: "step",
        bytes_done: 400_000_000,
        bytes_total: 1_000_000_000,
        bytes_per_second: 42_300_000,
        eta_s: 18,
      },
    };
    const jobs = [fastDownload, zeroSpeedDownload, noSpeedDownload, personDownload];
    let disconnectList = false;
    let detailPolls = 0;

    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" } } })
    );
    await page.route(/\/v1\/library(?:\?|$)/, (route) =>
      route.fulfill({
        json: {
          people: [
            {
              id: "ada",
              name: "Ada",
              files: [
                {
                  id: "ada-cram",
                  name: "ada.cram",
                  kind: "CRAM",
                  status: "being_made",
                  size_bytes: 20_000_000_000,
                  location: "/genomes/ada.cram",
                  job: "dl-person",
                  active_job: "dl-person",
                },
              ],
            },
          ],
          unassigned: [],
        },
      })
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
    await page.route("**/api/next/jobs/dl-fast?*", (route) => {
      detailPolls += 1;
      if (detailPolls >= 2) return route.abort();
      return route.fulfill({ json: fastDownload });
    });
    await page.route("**/api/next/jobs/dl-fast/log*", (route) =>
      route.fulfill({ status: 200, headers: { "content-type": "text/plain" }, body: "" })
    );

    await page.goto(`${url}/next/jobs`);
    const downloads = page.getByRole("region", { name: "Downloads", exact: true });
    await downloads.waitFor();

    const fastCard = downloads.getByRole("article", { name: /hs38/ });
    await fastCard.getByText("250 MB of 1 GB transferred", { exact: false }).waitFor();
    await fastCard.getByText("42.3 MB/s", { exact: true }).waitFor(); // locator-guard: dynamic computed transfer rate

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
    assert.equal(await fastCard.getByText("42.3 MB/s").count(), 0); // locator-guard: dynamic computed transfer rate

    // JobResult detail view shows speed + ETA initially, then hides both if the detail poll fails while the list stays healthy.
    disconnectList = false;
    await page.goto(`${url}/next/jobs/dl-fast`);
    const main = page.locator("main");
    await main.getByText("250 MB of 1 GB transferred · 42.3 MB/s", { exact: false }).waitFor(); // locator-guard: dynamic computed transfer bytes and speed
    await main.getByText("18 sec", { exact: false }).waitFor(); // locator-guard: dynamic computed ETA duration
    await main.getByText("Couldn’t load this job.").waitFor();
    await main.getByText("250 MB of 1 GB transferred", { exact: false }).waitFor();
    assert.equal(await main.getByText("42.3 MB/s").count(), 0); // locator-guard: dynamic computed transfer rate
    assert.equal(await main.getByText("18 sec").count(), 0); // locator-guard: dynamic computed ETA duration

    // Library row JobProgress shows live speed + ETA while connected, keeps its progress bar
    // rendered for a being_made file after disconnect, and hides both speed and ETA when disconnected.
    await page.goto(`${url}/next/`);
    const adaRow = page.getByRole("row", { name: /Ada/ });
    await adaRow.locator("progress").waitFor();
    await adaRow.getByText("42.3 MB/s", { exact: false }).waitFor(); // locator-guard: dynamic computed transfer rate
    await adaRow.getByText("18 sec", { exact: false }).waitFor(); // locator-guard: dynamic computed ETA duration
    disconnectList = true;
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await page.getByRole("banner").getByRole("status").getByText("Disconnected", { exact: true }).waitFor();
    assert.equal(
      await adaRow.locator("progress").count(),
      1,
      "being_made row must keep JobProgress mounted after disconnect"
    );
    assert.equal(await adaRow.getByText("42.3 MB/s").count(), 0); // locator-guard: dynamic computed transfer rate
    assert.equal(await adaRow.getByText("18 sec").count(), 0); // locator-guard: dynamic computed ETA duration
  }
);
