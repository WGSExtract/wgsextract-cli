import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join, resolve } from "node:path";
import { parseArgs } from "node:util";
import { chromium, webkit } from "playwright";
import { slugFor } from "./browser.mjs";
import { assertLibraryCoverage, libraryPersonRow } from "./installed-coverage-library.mjs";

const { values } = parseArgs({
  options: {
    url: { type: "string" },
    ref: { type: "string" },
    out: { type: "string" },
    browser: { type: "string", default: "chromium" },
  },
});
assert.ok(values.url && values.ref && values.out, "Supply --url, --ref and --out for the disposable parity fixture.");
const url = new URL("/next/", values.url);
assert.equal(url.protocol, "http:");
assert.equal(url.hostname, "127.0.0.1");
assert.ok(values.browser === "chromium" || values.browser === "webkit");
const out = resolve(values.out);
await mkdir(out, { recursive: true });
const browser = await (values.browser === "webkit" ? webkit : chromium).launch();

try {
  const page = await browser.newPage({
    viewport: { width: 1400, height: 900 },
    colorScheme: "light",
    locale: "en-US",
  });
  await page.route("**/*", (route) =>
    new URL(route.request().url()).origin === url.origin ? route.continue() : route.abort()
  );
  const shot = (name) => page.screenshot({ path: join(out, `${name}.png`), animations: "disabled" });
  const go = (route) => page.goto(new URL(route.replace(/^\/+/, ""), url).href);

  async function request(path, data, timeoutMs = 30_000) {
    const result = await page.evaluate(
      async ({ path, data, timeoutMs }) => {
        const token =
          globalThis.__GFC_API_TOKEN__ ?? globalThis.document.querySelector('meta[name="gfc-api-token"]')?.content;
        const response = await fetch(path, {
          method: data ? "POST" : "GET",
          signal: globalThis.AbortSignal.timeout(timeoutMs),
          headers: { "x-gfc-token": token, ...(data ? { "content-type": "application/json" } : {}) },
          body: data ? JSON.stringify(data) : undefined,
        });
        return { status: response.status, body: await response.json() };
      },
      { path, data, timeoutMs }
    );
    assert.ok(result.status < 300, `${path}: ${JSON.stringify(result.body)}`);
    return result.body;
  }

  await go("");
  const offline = page.getByRole("button", { name: "Stay offline" });
  await Promise.race([offline.waitFor(), page.getByRole("heading", { name: "Library", exact: true }).waitFor()]);
  if (await offline.isVisible()) {
    await offline.click();
    await offline.waitFor({ state: "hidden" });
    await go("");
  }
  const personRow = libraryPersonRow(page, "Reginald");
  await personRow.waitFor();
  const library = await request("/v1/library?include_unlisted=1");
  const person = library.people.find(({ name }) => name === "Reginald");
  const source = person?.files.find(({ kind }) => kind === "CRAM");
  assert.ok(source?.location);
  const params = { input: source.location, ref: resolve(values.ref) };
  const caveatText = "Average depth does not guarantee usable calls at the selected markers.";

  async function checkSourceCaveat() {
    const info = page
      .getByRole("region", { name: "Source file" })
      .getByRole("button", { name: "Mean depth", exact: true });
    await info.waitFor();
    assert.equal(await info.getAttribute("aria-expanded"), "false");
    await info.focus();
    const tooltip = page.getByRole("tooltip");
    await tooltip.waitFor();
    assert.equal(await tooltip.innerText(), caveatText);
    assert.equal(await info.getAttribute("aria-expanded"), "true");
    assert.equal(await info.getAttribute("aria-describedby"), await tooltip.getAttribute("id"));
    await page.keyboard.press("Escape");
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await info.getAttribute("aria-expanded"), "false");
    assert.equal(await info.evaluate((button) => button === globalThis.document.activeElement), true);
    await info.evaluate((button) => button.blur());
  }

  await go("task/microarray");
  await checkSourceCaveat();

  async function coverageJob(label, options) {
    const { id } = await request("/v1/ops/qc/coverage", { ...params, ...options });
    const deadline = Date.now() + 30_000;
    while (Date.now() < deadline) {
      const job = await request(`/api/next/jobs/${id}`, undefined, Math.max(1, deadline - Date.now()));
      if (job.status === "succeeded") {
        await go(`jobs/${id}`);
        return id;
      }
      assert.ok(["queued", "running"].includes(job.status), JSON.stringify(job.error));
      await new Promise((resolve) => setTimeout(resolve, Math.min(300, Math.max(0, deadline - Date.now()))));
    }
    assert.fail(`Coverage job did not finish: ${label}`);
  }

  await coverageJob("quick", { quick: true, region: "chr1:101-200", table_format: "tsv" });
  const result = page.getByRole("region", { name: "Coverage result" });
  await result.getByText("Region: chr1:101-200 · Sampled").waitFor(); // locator-guard: dynamic — composed fixture region and coverage status
  await result.getByRole("cell", { name: "≈ 100%" }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
  assert.equal(await result.getByText("Mean depth", { exact: true }).count(), 0);
  await shot("sampled-job-result");

  const exactJobId = await coverageJob("exact", { with_bins: true, table_format: "tsv" });
  await result.getByText("Whole file · Measured").waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
  await result.getByText("Reference N gaps not excluded", { exact: true }).first().waitFor();
  await result.getByRole("table", { name: "Chromosome coverage" }).getByRole("cell", { name: "<0.1×" }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
  await result.getByRole("table", { name: "Depth bands" }).getByRole("cell", { name: "99.17%" }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
  await shot("exact-job-result");

  await go(`people/${slugFor(person.id)}`);
  await page.getByRole("heading", { name: "Reginald", exact: true }).waitFor();
  const coverage = page.getByRole("region", { name: "Coverage", exact: true });
  await coverage.getByRole("button", { name: "Recalculate", exact: true }).waitFor();
  await coverage.getByRole("link", { name: "Options…", exact: true }).waitFor();
  await coverage.getByText("Measured", { exact: true }).waitFor();
  const chartInfo = coverage.getByRole("figure").getByRole("button", { name: "Mean depth", exact: true });
  await chartInfo.focus();
  await page.getByRole("tooltip").getByText("Mean depth by chromosome.", { exact: false }).waitFor();
  await page.keyboard.press("Escape");
  await chartInfo.evaluate((button) => button.blur());
  assert.equal(await coverage.getByText("With male sex evidence", { exact: false }).count(), 0);
  await shot("person-measured");
  await coverage.locator("summary").filter({ hasText: "Chromosome coverage" }).click();
  const table = coverage.getByRole("table", { name: "Chromosome coverage" });
  await table.getByRole("rowheader", { name: "chr1", exact: true }).waitFor();
  assert.equal(await table.getByRole("rowheader", { name: "chrM", exact: true }).count(), 0); // locator-guard: dynamic — fixture result value
  await shot("person-table");

  await go("");
  const exactOutcome = await request(`/api/next/jobs/${exactJobId}/coverage`);
  const measuredLibrary = await request("/v1/library?include_unlisted=1");
  assertLibraryCoverage(measuredLibrary, person.id, source.id, exactJobId, exactOutcome);
  await personRow.getByRole("cell", { name: "<0.1×", exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
  await shot("library-measured");

  await go(`task/microarray/${slugFor(person.id)}`);
  await checkSourceCaveat();
  await shot("dna-test-measured");

  await go(`task/microarray/${slugFor(person.id)}?tool=microarray`);
  const inlineCaveat = page.locator("p.source-note").filter({ hasText: caveatText });
  await inlineCaveat.waitFor();
  assert.equal(await inlineCaveat.innerText(), caveatText);
  await shot("microarray-full-form-measured");
  console.log(`Installed coverage checks passed in ${values.browser}.`);
} finally {
  await browser.close();
}
