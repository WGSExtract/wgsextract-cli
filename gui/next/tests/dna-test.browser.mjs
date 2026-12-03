import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w5/", import.meta.url));

test("DNA-test format choices preview outputs and submit a local job", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const outbound = [];
  page.on("request", (request) => { if (!request.url().startsWith(`${url}/`)) outbound.push(request.url()); });

  await page.goto(`${url}/next/#dna-test`);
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
  const person = library.people.find((person) => person.files.some((file) => file.tag === "BAM" && file.path.startsWith("/") && file.status === "ready"));
  await page.goto(`${url}/next/#dna-test/${person.id}`);
  await page.getByRole("heading", { name: `DNA-test files for ${person.name}` }).waitFor();
  assert.equal(await page.getByRole("textbox", { name: "Local file path" }).count(), 0);
  assert.equal(await page.getByRole("combobox", { name: "Made from" }).locator('option[value=""]').count(), 0);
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
  await preview.getByText("23andMe · v5").waitFor();
  await preview.getByText(/CombinedKit v5/).waitFor();
  await mkdir(output, { recursive: true });
  for (const theme of ["light", "dark"]) {
    await page.getByLabel("Color theme").selectOption(theme);
    await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
    await page.screenshot({ path: `${output}/dna-test-${theme}.png`, animations: "disabled" });
  }

  const [response] = await Promise.all([
    page.waitForResponse((response) =>
      response.url() === `${url}/v1/ops/microarray` && response.request().method() === "POST", { timeout: 10_000 }),
    run.click(),
  ]);
  assert.equal(response.ok(), true, await response.text());
  assert.equal(response.request().postDataJSON().formats, "23andme_v5");
  assert.equal(response.request().postDataJSON().download, false);
  const job = await response.json();
  const jobLink = page.getByRole("link", { name: "View job" });
  assert.equal(await jobLink.getAttribute("href"), `#jobs/${job.id}`);
  await page.getByRole("link", { name: person.name, exact: true }).filter({ visible: true }).last().click();
  await page.getByRole("link", { name: "DNA-test files" }).click();
  assert.equal(await jobLink.getAttribute("href"), `#jobs/${job.id}`);
  await page.goto(`${url}/next/#dna-test/not-in-library`);
  await page.getByText("This person isn’t available in the library.").waitFor();
  assert.equal(await customPath.count(), 0);
  assert.deepEqual(outbound, []);
});
