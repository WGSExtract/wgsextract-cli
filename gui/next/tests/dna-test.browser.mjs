import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w5/", import.meta.url));

async function openPage(t) {
  const browser = await launchBrowser(t);
  return browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
}

test(
  "DNA-test restores a non-first library source and submitted formats after navigation",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    const outbound = [];
    page.on("request", (request) => {
      if (!request.url().startsWith(`${url}/`)) outbound.push(request.url());
    });

    await page.goto(`${url}/next/dna-test`);
    const run = page.getByRole("button", { name: "Make the files" });
    assert.equal(await run.isDisabled(), true);
    const customPath = page.getByRole("textbox", { name: "Made from" });
    await customPath.fill("/data/first.vcf");
    const more = page.getByText("More options", { exact: true });
    await more.click();
    const sample = page.getByLabel("VCF sample");
    const reference = page.getByLabel("Reference FASTA");
    await sample.fill("S1");
    await reference.fill("/data/first.fa");
    await customPath.fill("/data/second.vcf");
    assert.equal(await sample.inputValue(), "");
    assert.equal(await reference.inputValue(), "");
    const library = await (await fetch(`${url}/v1/library`)).json();
    const person = library.people.find((person) =>
      person.files.some((file) => file.tag === "BAM" && file.path.startsWith("/") && file.status === "ready")
    );
    const path = "/data/second-source.vcf.bgz";
    person.files.push({
      id: "second-source",
      path,
      name: "second-source.vcf.bgz",
      tag: "VCF",
      status: "ready",
      size_gb: 1,
    });
    await page.route(`${url}/v1/library`, (route) => route.fulfill({ json: library }));
    await page.reload();
    await page.goto(`${url}/next/dna-test/${slugFor(person.id)}`);
    await page.getByRole("heading", { name: `Microarray files for ${person.name}` }).waitFor();
    assert.equal(await page.getByRole("textbox", { name: "Local file path" }).count(), 0);
    const source = page.getByRole("region", { name: "Source file" });
    await source.getByText("Change source", { exact: true }).click();
    await source.getByRole("radio", { name: /second-source/ }).check();
    await more.click();
    const depth = page.getByLabel("Minimum depth");
    await depth.fill("10");
    await depth.clear();
    await more.click();
    await page.getByRole("checkbox", { name: /GEDmatch/ }).uncheck();
    await page.getByRole("checkbox", { name: /MyHeritage/ }).uncheck();
    assert.equal(await run.isDisabled(), true);
    await page.getByRole("checkbox", { name: /23andMe/ }).check();
    const preview = page.getByRole("region", { name: "Output preview" });
    await preview.getByText(/23andMe · v5/).waitFor();
    await preview.getByText(/CombinedKit v5/).waitFor();
    await preview.getByText("2 microarray files", { exact: true }).waitFor();
    await preview.getByText("Saves locally. Find the files and next steps in Jobs.").waitFor();
    await preview.getByText(/Time: Unknown/).waitFor();
    await mkdir(output, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: theme });
      await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
      await page.screenshot({ path: `${output}/dna-test-${theme}.png`, animations: "disabled" });
    }

    const [response] = await Promise.all([
      page.waitForResponse(
        (response) => response.url() === `${url}/v1/ops/microarray` && response.request().method() === "POST",
        { timeout: 10_000 }
      ),
      run.and(page.locator(":enabled")).press("Enter"),
    ]);
    assert.equal(response.ok(), true, await response.text());
    assert.equal(response.request().postDataJSON().formats, "23andme_v5");
    assert.equal(response.request().postDataJSON().download, false);
    const job = await response.json();
    const jobLink = page.getByRole("link", { name: /View (job|result)/ });
    assert.equal(await jobLink.getAttribute("href"), `/next/jobs/${job.id}`);
    await page.getByRole("banner").getByRole("link", { name: person.name, exact: true }).click();
    await page.getByRole("heading", { name: person.name, exact: true }).waitFor();
    const exportLink = page.getByRole("main").getByRole("link", { name: /^(Microarray files|Make another export)$/ });
    assert.equal(await exportLink.count(), 1, await page.locator("main").innerText());
    await exportLink.click();
    assert.equal(await jobLink.getAttribute("href"), `/next/jobs/${job.id}`);
    await source.getByText("second-source.vcf.bgz", { exact: true }).waitFor();
    await preview.getByText("23andMe · v5 · CombinedKit v5").waitFor();
    await page.goto(`${url}/next/dna-test/not-in-library`);
    await page.getByText("This person isn’t available in the library.").waitFor();
    assert.equal(await customPath.count(), 0);
    assert.deepEqual(outbound, []);
  }
);

test(
  "DNA-test can start a new export after a failed manual submission, but not while it is active",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const page = await openPage(t);
    let release;
    const finish = new Promise((resolve) => {
      release = resolve;
    });
    t.after(() => release());
    await page.route("**/v1/jobs/*/events", async (route) => {
      await finish;
      await route.fulfill({ contentType: "text/event-stream", body: 'event: status\ndata: {"status":"failed"}\n\n' });
    });

    await page.goto(`${url}/next/dna-test`);
    const input = page.getByRole("textbox", { name: "Made from" });
    await input.fill("/data/manual.vcf.bgz");
    await page.getByRole("button", { name: "Make the files" }).click();
    const job = page.getByRole("link", { name: "View job" });
    const restart = page.getByRole("button", { name: "Start a new export" });
    await job.waitFor();
    assert.equal(await restart.count(), 0);
    await page.getByRole("link", { name: "Library", exact: true }).click();
    await page.goBack();
    await job.waitFor();
    assert.equal(await input.inputValue(), "/data/manual.vcf.bgz");
    release();
    await restart.click();
    await page.getByRole("button", { name: "Make the files" }).and(page.locator(":enabled")).waitFor();
  }
);

test(
  "#1992: the DNA-test action stays in view and directs blocked estimates to the local repair",
  { timeout: 30_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const page = await openPage(t);
    await page.setViewportSize({ width: 1100, height: 620 });
    const input = "/data/unindexed.bam";
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: {
          ready: false,
          diagnostics: [{ code: "index_missing", message: "No usable index.", repair_op: "reads/index", path: input }],
          disk: [{ paths: [], estimated_bytes: 2000, available_bytes: 9000 }],
        },
      })
    );

    await page.goto(`${url}/next/dna-test`);
    await page.getByRole("textbox", { name: "Made from" }).fill(input);
    const action = page.getByRole("region", { name: "Output preview" });
    const repair = page.getByRole("list", { name: "Check results" }).getByRole("link", { name: "Open index repair" });
    await repair.waitFor();
    await action.getByText(/9 kB available/).waitFor();
    const run = page.getByRole("button", { name: "Make the files" });
    assert.equal(await run.isDisabled(), true);
    const main = page.getByRole("main");
    await main.evaluate((element) => {
      element.scrollTop = 0;
    });
    const before = await run.boundingBox();
    await main.evaluate((element) => {
      element.scrollTop = element.scrollHeight;
    });
    const after = await run.boundingBox();
    assert.ok(before.y + before.height <= 620 && Math.abs(before.y - after.y) <= 1);
    await repair.press("Enter");
    await page.waitForURL(/\/next\/tools\/sort-index\?op=reads%2Findex/);
    assert.equal(page.url().includes(input), false);
  }
);

test("#1992: an unconfirmed export only resends the same job ID and settings", { timeout: 30_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-guided"]);
  const page = await openPage(t);
  page.setDefaultTimeout(12_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  const attempts = [];
  await page.route("**/v1/ops/microarray", async (route) => {
    if (route.request().method() === "GET")
      return route.fulfill({ json: { op: "microarray", params: { properties: {} } } });
    const id = route.request().headers()["x-wgse-job-id"];
    attempts.push({ id, body: route.request().postDataJSON() });
    if (attempts.length === 1) return route.abort();
    await route.fulfill({ status: 202, json: { id } });
  });
  await page.route("**/api/next/jobs/*?connect=1", (route) =>
    route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
  );
  await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
  await page.goto(`${url}/next/dna-test`);
  await page.getByRole("textbox", { name: "Made from" }).fill("/data/example.vcf");
  await page.getByRole("button", { name: "Make the files" }).click();
  await page.getByRole("button", { name: "Find submitted job" }).click();
  await page.getByRole("button", { name: "Resend export" }).click();
  const link = page.getByRole("link", { name: "View job" });
  await link.waitFor();
  assert.ok(attempts[0].id);
  assert.equal(await link.getAttribute("href"), `/next/jobs/${attempts[0].id.slice(0, 8)}`);
  assert.deepEqual(attempts, [attempts[0], attempts[0]]);
});
