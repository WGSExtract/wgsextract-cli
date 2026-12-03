import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w5c/", import.meta.url));

async function openPage(t) {
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  return browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
}

test("guided Convert submits a subset in a separate folder and only shows the job beside the submitted task", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
  const page = await openPage(t);
  const source = page.getByRole("textbox", { name: "From", exact: true });
  const outbound = [];
  page.on("request", (request) => { if (!request.url().startsWith(`${url}/`)) outbound.push(request.url()); });

  const library = await (await fetch(`${url}/v1/library`)).json();
  const person = library.people.find((person) => person.files.find((file) => file.tag === "BAM" && file.status === "ready"));
  await page.goto(`${url}/next/#person/${encodeURIComponent(person.id)}`);
  await page.locator(`a[href="#convert/${encodeURIComponent(person.id)}"]`).click();
  await page.getByRole("heading", { name: `Convert ${person.name}’s BAM` }).waitFor();
  assert.equal(await page.getByLabel("From").evaluate((control) => control.tagName), "SELECT");
  await page.getByRole("radio", { name: /^CRAM/ }).check();
  const run = page.getByRole("button", { name: "Convert", exact: true });
  await run.waitFor();
  await page.waitForFunction(() => Array.from(document.querySelectorAll("button")).some((button) => button.textContent.trim() === "Convert" && !button.disabled));
  await mkdir(output, { recursive: true });
  for (const theme of ["light", "dark"]) {
    await page.getByLabel("Color theme").selectOption(theme);
    await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
    await page.screenshot({ path: `${output}/convert-${theme}.png`, animations: "disabled" });
  }

  await page.getByRole("link", { name: "Use a different file" }).click();
  await source.fill("/data/fixture.bam");
  await page.getByRole("radio", { name: /Subset reads/ }).check();
  const percent = page.getByLabel("Reads to keep (%)");
  await percent.fill("100");
  assert.equal(await run.isDisabled(), true);
  await percent.fill("25");
  assert.equal(await page.getByRole("button", { name: /delete|trash|remove/i }).count(), 0);
  const endpoint = `${url}/v1/ops/extract/bam-subset`;
  await page.route(endpoint, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fulfill({ status: 409, json: { error: { code: "workspace_busy" } } });
  });
  await run.click();
  await page.getByText(/The workspace is busy/).waitFor();
  await page.unroute(endpoint);
  let firstId;
  await page.route(endpoint, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    firstId = route.request().headers()["x-wgse-job-id"];
    await route.abort();
  });
  await run.click();
  const checkSubmission = page.getByRole("button", { name: "Check submission" });
  await checkSubmission.click();
  await page.getByText(/No job was found with this ID/).waitFor();
  await page.unroute(endpoint);
  let receipt;
  await page.route(endpoint, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    const response = await route.fetch();
    receipt = { ok: response.ok(), body: await response.json(), request: route.request() };
    await route.abort();
  });
  await page.getByRole("button", { name: "Retry this submission" }).click();
  await checkSubmission.click();
  const viewJob = page.getByRole("link", { name: "View job" });
  await viewJob.waitFor();
  assert.equal(receipt.ok, true, JSON.stringify(receipt.body));
  const { outdir, ...params } = receipt.request.postDataJSON();
  assert.deepEqual(params, { input: "/data/fixture.bam", fraction: 0.25, network: "off" });
  const requestId = receipt.request.headers()["x-wgse-job-id"];
  assert.equal(requestId, firstId);
  assert.match(requestId, /^[a-f0-9-]{36}$/);
  assert.equal(outdir, `/data/WGSEv6/convert-${requestId}`);
  const job = receipt.body;
  assert.equal(job.id, requestId);
  await source.fill("/data/fixture.cram");
  await page.getByRole("radio", { name: /^BAM / }).check();
  assert.equal(await viewJob.count(), 0);
  await source.fill("/data/fixture.bam");
  await page.getByRole("radio", { name: /Subset reads/ }).check();
  await viewJob.waitFor();
  assert.equal(await viewJob.getAttribute("href"), `#jobs/${job.id}`);
  assert.equal(await run.isDisabled(), true);
  await viewJob.click();
  await page.getByRole("heading", { name: "extract/bam-subset", exact: true }).waitFor();
  assert.ok(page.url().endsWith(`#jobs/${job.id}`));
  await page.goBack();
  await page.getByRole("heading", { name: "Convert genome files" }).waitFor();
  await source.fill("/data/fixture.bam");
  await page.getByRole("radio", { name: /Subset reads/ }).check();
  await viewJob.click();
  await page.reload();
  await page.getByRole("heading", { name: "extract/bam-subset", exact: true }).waitFor();
  assert.deepEqual(outbound, []);
});

test("the read-only preview reports unavailable conversion and never uses an unassigned file for a person", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await openPage(t);
  await page.goto(`${url}/next/#convert/not-in-library`);
  await page.getByText("This person isn’t available in the library.").waitFor();
  assert.equal(await page.getByLabel("From").count(), 0);
  await page.getByRole("link", { name: "Use a different file" }).click();
  await page.getByRole("textbox", { name: "From", exact: true }).fill("/data/fixture.bam");
  await page.getByText(/This conversion isn’t available/).waitFor();
  assert.equal(await page.getByRole("button", { name: "Convert", exact: true }).isDisabled(), true);
  await page.setViewportSize({ width: 390, height: 900 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
});

test("Library refreshes when a conversion finishes after leaving the form", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-guided"]);
  const page = await openPage(t);
  const library = await (await fetch(`${url}/v1/library`)).json();
  let finished = false;
  await page.route(`${url}/v1/library`, (route) => route.fulfill({ json: {
    ...library, unassigned: finished ? [...library.unassigned, {
      id: "conversion-output", name: "new-output.bam", tag: "BAM", status: "ready", size_gb: 1,
    }] : library.unassigned,
  } }));
  await page.route(`${url}/v1/jobs/*`, (route) => route.fulfill({ json: {
    id: route.request().url().split("/").at(-1), status: finished ? "succeeded" : "running",
  } }));
  await page.goto(`${url}/next/#convert`);
  await page.getByRole("textbox", { name: "From", exact: true }).fill("/data/fixture.cram");
  await page.getByRole("button", { name: "Convert", exact: true }).click();
  await page.getByRole("link", { name: "View job" }).waitFor();
  await page.getByRole("link", { name: "Library", exact: true }).click();
  assert.equal(await page.getByText("new-output.bam").count(), 0);
  finished = true;
  await page.getByText("new-output.bam").waitFor();
});

test("guided mock submissions cannot be enabled on the real API preview", { timeout: 10_000 }, async (t) => {
  await assert.rejects(startPreview(t, ["--mock-guided", "--api", "real"]), /requires a loopback mock preview/);
});
