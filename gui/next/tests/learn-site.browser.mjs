import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { launchBrowser } from "./browser.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));

test("site-mode Learn islands hydrate from file:// without errors and respond to their controls", async (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "learn-site-client-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const output = path.join(dir, "learn.json");
  execFileSync(process.execPath, ["scripts/build-learn-site.mjs", output, "--client-dir", dir], {
    cwd: root,
    stdio: "pipe",
  });
  const { pages } = JSON.parse(readFileSync(output, "utf8"));
  for (const page of pages) {
    const scripts = page.scripts.map((script) => `<script defer src="${script}"></script>`).join("");
    writeFileSync(
      path.join(dir, page.path),
      `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>${page.title}</title>${scripts}</head>` +
        `<body><main>${page.body}</main></body></html>`
    );
  }
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  const problems = [];
  page.on("console", (message) => {
    if (["error", "warning"].includes(message.type())) problems.push(message.text());
  });
  page.on("pageerror", (error) => problems.push(String(error)));
  page.on("request", (request) => {
    if (!request.url().startsWith("file:")) problems.push(`network request: ${request.url()}`);
  });
  const open = (file) => page.goto(pathToFileURL(path.join(dir, file)).href);

  await open("sequencing.html");
  const coverage = page.locator('[data-learn-island="coverage-breadth"][data-hydrated]');
  const exome = coverage.getByRole("button", { name: "30× exome" });
  await exome.click();
  assert.equal(await exome.getAttribute("aria-pressed"), "true");
  await coverage
    .getByRole("status")
    .getByText(/Exome sequencing/)
    .waitFor();

  await open("variants.html");
  const support = page.locator('[data-learn-island="genotype-support"][data-hydrated]');
  await support.getByRole("slider", { name: /Reference A reads/ }).focus();
  for (let step = 0; step < 5; step += 1) await page.keyboard.press("ArrowLeft");
  await support.getByRole("status").getByText("1/1", { exact: true }).waitFor();
  assert.equal(await support.locator(".reads:not(.alternate) > span").count(), 0);

  await open("glossary.html");
  const glossary = page.locator('[data-learn-island="glossary"][data-hydrated]');
  const entries = glossary.locator("#learn-entries > article");
  const total = await entries.count();
  await glossary.getByRole("searchbox").fill("haplogroup");
  await glossary
    .getByRole("status")
    .getByText(/^3 of /)
    .waitFor();
  assert.ok((await entries.count()) < total);
  await glossary.getByRole("searchbox").fill("");
  await glossary.getByRole("navigation").first().waitFor();
  assert.match(await entries.first().getByRole("link").first().getAttribute("href"), /^glossary\.html#term-/);
  assert.equal(await glossary.locator('a[href^="/next/"]').count(), 0);

  assert.deepEqual(problems, []);
});
