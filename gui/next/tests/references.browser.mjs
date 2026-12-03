import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w4/", import.meta.url));

test("#1999: reference inventory keeps removal behind opt-in and confirmation, and recovers after a conflict", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-shell"; });

  const library = "/fixtures/reference";
  const status = {
    referenceLibrary: { path: library, exists: true },
    referenceGenomeLibrary: { available: true },
    genomes: [{ name: "hs38.fa.gz", configured: true, faiIndex: true, gziIndex: true, dictionary: true }],
    annotations: { clinvar: { hg38: { file: "clinvar_hg38.vcf.gz", installed: false } } },
    vepCache: { versions: [] },
  };
  const token = "1".repeat(64);
  const partial = { code: "hs37d5", file: "hs37d5.fa.gz", build: "GRCh37", status: "incomplete", size_bytes: 300_000_000, removal_token: token };
  const missing = { code: "hs38d1", file: "hs38d1.fa.gz", build: "GRCh38", status: "missing", size_bytes: 0 };
  const listing = {
    genomes: [
      { code: "hs38", file: "hs38.fa.gz", build: "GRCh38", status: "installed", size_bytes: 3_100_000_000 },
      partial,
      missing, { ...missing, source: "another mirror" },
    ],
  };
  let unavailable = true;
  let removalAllowed = false;
  let attempts = 0;
  await page.route("**/api/next/references", (route) => {
    if (unavailable) return route.fulfill({ status: 503 });
    return route.fulfill({ json: { status, listing, removalAllowed } });
  });
  await page.route("**/api/next/references/remove", (route) => {
    assert.deepEqual(route.request().postDataJSON(), { library, genome: "hs37d5", expected: token, confirmed: true });
    if (++attempts === 1) return route.fulfill({ status: 409 });
    partial.status = "missing";
    return route.fulfill({ json: { bytes_freed: partial.size_bytes } });
  });

  await page.goto(`${url}/next/`);
  await page.getByRole("link", { name: "Reference data" }).click();
  await page.getByRole("heading", { name: "Reference data" }).waitFor();
  await page.getByRole("alert").waitFor();
  unavailable = false;
  const refresh = page.getByRole("button", { name: "Refresh" });
  await refresh.click();
  await page.getByText("Configured default").waitFor();
  assert.equal(await page.getByRole("row", { name: /hs38d1 .*Not installed/ }).count(), 1);
  const genome = page.getByRole("row", { name: /^hs38 GRCh38/ });
  assert.match(await genome.innerText(), /BGZF \(\.gzi\)/);
  assert.match(await page.getByRole("row", { name: /ClinVar/ }).innerText(), /Needs index/);
  assert.equal(await page.getByRole("button", { name: /^Remove/ }).count(), 0);

  removalAllowed = true;
  await refresh.click();
  const remove = page.getByRole("button", { name: "Remove hs37d5" });
  await remove.waitFor();
  assert.equal(await page.getByRole("button", { name: "Remove hs38", exact: true }).count(), 0);
  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/references-light.png` });
  await page.getByLabel("Color theme").selectOption("dark");
  await page.screenshot({ path: `${output}/references-dark.png` });

  await remove.click();
  const confirm = page.getByRole("dialog", { name: "Remove hs37d5?" });
  await confirm.getByRole("button", { name: "Keep it" }).click();
  assert.equal(attempts, 0);
  await remove.click();
  await confirm.getByRole("button", { name: "Remove hs37d5" }).click();
  await page.getByText(/The server refused removal/).waitFor();
  await remove.click();
  await confirm.getByRole("button", { name: "Remove hs37d5" }).click();
  await page.getByText("hs37d5 removed.").waitFor();
  await page.getByRole("table", { name: "Other reference genomes" }).getByRole("row", { name: /hs37d5 .*Not installed/ }).waitFor();

  status.referenceLibrary.exists = false;
  status.genomes[0].gziIndex = false;
  removalAllowed = false;
  await refresh.click();
  await page.getByText(/annotation library is unavailable/).waitFor();
  assert.match(await genome.innerText(), /Needs index/);
  assert.equal(await page.getByRole("table", { name: "Extra data for annotation" }).count(), 0);
});
