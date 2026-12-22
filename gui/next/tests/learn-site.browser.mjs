import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { lessons } from "../src/routes/learn/content/lessons.ts";
import { launchBrowser } from "./browser.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));

function buildLearnPages(t) {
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
      `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>${page.title}</title>${scripts}` +
        `<style>${page.css.join("\n")}</style></head>` +
        `<body><main>${page.body}</main></body></html>`
    );
  }
  return dir;
}

async function choose(scope, name, status, result) {
  const button = scope.getByRole("button", { name, exact: true });
  assert.equal(await button.getAttribute("aria-pressed"), "false", name);
  await button.click();
  assert.equal(await button.getAttribute("aria-pressed"), "true", name);
  assert.match(await status.innerText(), result);
}

async function checkSequencing(article) {
  const coverage = article.locator('[data-diagram="coverage-breadth"]');
  const status = coverage.getByRole("status");
  await choose(coverage, "30× exome", status, /Exome sequencing/);
  await choose(coverage, "2× low-pass WGS", status, /Low-pass whole-genome sequencing/);
  await choose(coverage, "30× WGS", status, /Whole-genome sequencing/);
}

async function checkVariants(article) {
  const alleles = article.locator('[data-diagram="allele-genotype"]');
  const first = alleles.getByRole("group", { name: "Copy 1" });
  const second = alleles.getByRole("group", { name: "Copy 2" });
  const genotype = alleles.getByRole("status");
  await choose(first, "G, alternate (1)", genotype, /1\/1.*Homozygous alternate/s);
  await choose(first, "A, reference (0)", genotype, /0\/1.*Heterozygous/s);
  await choose(second, "A, reference (0)", genotype, /0\/0.*Homozygous reference/s);
  await choose(second, "G, alternate (1)", genotype, /0\/1.*Heterozygous/s);

  const sequence = article.locator('[data-diagram="sequence-change"]');
  const change = sequence.getByRole("status");
  await choose(sequence, "Insertion", change, /Insertion:.*POS 2, REF C, ALT CG/s);
  await choose(sequence, "Deletion", change, /Deletion:.*POS 1, REF AC, ALT A/s);
  await choose(sequence, "SNV", change, /SNV:.*POS 2, REF C, ALT G/s);

  const support = article.locator('[data-diagram="genotype-support"]');
  const minimum = { position: { x: 2, y: 10 } };
  await support.getByRole("slider", { name: /Reference A reads/ }).click(minimum);
  assert.match(await support.getByRole("status").innerText(), /1\/1.*Homozygous alternate/s);
  assert.equal(await support.locator(".reads:not(.alternate) > span").count(), 0);
  await support.getByRole("slider", { name: /Alternate G reads/ }).click(minimum);
  assert.match(await support.getByRole("status").innerText(), /No call: fewer than two reads/);
  assert.equal(await support.locator(".reads.alternate > span").count(), 0);
}

test("site-mode Learn islands hydrate from file:// without errors and respond to their controls", async (t) => {
  // Also exercise the full site build with: node tests/learn-site.browser.mjs <site>/learn
  const dir = process.argv[2] ?? buildLearnPages(t);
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

  for (const { id } of lessons) {
    await open(`${id}.html`);
    const article = page.locator(".learn-article");
    await article.waitFor();
    // Count even controls outside known islands, so a new interactive lesson needs a click test.
    const controls = ":is(button, input, select, textarea)";
    const count = await article.locator(controls).count();
    assert.equal(count, { sequencing: 3, variants: 9 }[id] ?? 0, id);
    assert.equal(await article.locator(`[data-hydrated] ${controls}`).count(), count, id);
    if (id === "sequencing") await checkSequencing(article);
    if (id === "variants") await checkVariants(article);
    for (const details of await article.locator("details").all()) {
      await details.locator("summary").click();
      assert.equal(await details.evaluate((element) => element.open), true, id);
      await details.locator("summary").click();
      assert.equal(await details.evaluate((element) => element.open), false, id);
    }
  }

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
