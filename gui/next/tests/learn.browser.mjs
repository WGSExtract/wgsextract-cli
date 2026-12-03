import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w4-learn/", import.meta.url));

test("Learn works offline, links lessons and glossary terms, and opens docs only on click", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const external = [];
  await context.route(/^https?:\/\//, async (request) => {
    const destination = request.request().url();
    if (destination.startsWith(`${url}/`)) await request.continue();
    else {
      external.push(destination);
      await request.fulfill({ contentType: "text/html", body: "<title>Public documentation</title>" });
    }
  });
  const page = await context.newPage();
  await page.goto(`${url}/next/`);
  const learn = page.getByRole("link", { name: "Learn", exact: true });
  await learn.click();
  await page.getByRole("heading", { name: "Understand your genome" }).waitFor();
  assert.equal(await learn.getAttribute("aria-current"), "page");
  assert.equal(await page.getByRole("link", { name: "Library", exact: true }).getAttribute("aria-current"), null);
  const lessons = page.getByRole("navigation", { name: "Genomics basics lessons" });
  assert.equal(await lessons.getByRole("link").count(), 8);

  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/learn-light.png`, animations: "disabled" });
  await page.getByLabel("Color theme").selectOption("dark");
  await page.screenshot({ path: `${output}/learn-dark.png`, animations: "disabled" });
  await lessons.getByRole("link", { name: /DNA & genomes/ }).click();
  await page.getByRole("heading", { name: "DNA & genomes", exact: true }).waitFor();
  assert.equal(await page.getByRole("img", { name: "From a cell to DNA letters" }).count(), 1);
  await page.screenshot({ path: `${output}/lesson-dark.png`, animations: "disabled" });
  await page.getByLabel("Color theme").selectOption("light");
  await page.screenshot({ path: `${output}/lesson-light.png`, animations: "disabled" });

  const variant = page.locator("#variation").getByRole("link", { name: "variant", exact: true });
  await variant.scrollIntoViewIfNeeded();
  await page.waitForFunction(() => document.documentElement.scrollTop > 400);
  await variant.click();
  await page.waitForFunction(() => document.activeElement?.id === "term-variant");
  await page.goBack();
  await page.getByRole("heading", { name: "DNA & genomes", exact: true }).waitFor();
  await page.waitForFunction(() => document.documentElement.scrollTop > 400);
  await page.locator("#dna").getByRole("link", { name: "DNA", exact: true }).click();
  await page.waitForFunction(() => document.activeElement?.id === "term-dna");
  const glossary = page.getByRole("link", { name: "Glossary", exact: true });
  await glossary.click();
  await page.waitForFunction(() => document.activeElement?.id === "learn-glossary");
  await glossary.click();
  await page.waitForFunction(() => document.activeElement?.id === "learn-glossary");
  const search = page.getByRole("searchbox", { name: "Search the full glossary" });
  await search.fill("no term can match this text");
  await page.getByRole("status").filter({ hasText: /try another search term/i }).waitFor();
  await search.fill("Binary Alignment Map");
  const bam = page.getByRole("heading", { name: "BAM · Binary Alignment Map" });
  await bam.waitFor();
  await bam.locator("..").getByRole("link", { name: "Read the lesson" }).click();
  await page.waitForFunction(() => document.activeElement?.id === "bam");
  await page.reload();
  await page.waitForFunction(() => document.activeElement?.id === "bam");
  await page.route(`${url}/classic/`, (request) => request.fulfill({ contentType: "text/html", body: "<title>Classic</title>" }));
  await page.locator("#computing").getByRole("link", { name: "Open Classic" }).click();
  await page.waitForURL(`${url}/classic/`);

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${url}/next/#learn/sequencing`);
  await page.getByRole("heading", { name: "How sequencing works" }).waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth), false);
  await page.goto(`${url}/next/#learn`);
  const wiki = page.getByRole("link", { name: "H600 Project wiki" });
  await wiki.waitFor();
  assert.deepEqual(external, []);
  const [popup] = await Promise.all([page.waitForEvent("popup"), wiki.click()]);
  await popup.waitForURL("https://h600.org/wiki/HomePage");
  assert.deepEqual(external, ["https://h600.org/wiki/HomePage"]);
});
