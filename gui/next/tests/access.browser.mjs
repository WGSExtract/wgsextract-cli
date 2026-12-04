import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w4-viewer/", import.meta.url));

test("Phone access shows no pairing controls and the demo viewer does not pretend to have local tracks", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const remote = [];
  page.on("request", (request) => { if (!request.url().startsWith(`${url}/`)) remote.push(request.url()); });
  await page.goto(`${url}/next/#phone`);
  const phone = page.getByRole("link", { name: "Phone access" });
  await page.getByRole("heading", { name: "Phone access" }).waitFor();
  assert.equal(await phone.getAttribute("aria-current"), "page");
  await page.getByText("Not available yet").waitFor();
  await page.getByText(/no public port forwarding or cloud relay/).waitFor();
  assert.equal(await page.locator("main").getByRole("button").count(), 0);
  assert.equal(await page.getByRole("switch").count(), 0);

  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/phone-light.png`, animations: "disabled" });
  await page.getByLabel("Color theme").selectOption("dark");
  await page.screenshot({ path: `${output}/phone-dark.png`, animations: "disabled" });
  await page.getByRole("link", { name: "Genome viewer" }).click();
  await page.getByRole("heading", { name: "Genome viewer", exact: true }).waitFor();
  await page.getByText(/available in the installed app/).waitFor();
  assert.equal(await page.getByRole("link", { name: "Choose files manually" }).count(), 0);
  assert.equal(await page.getByRole("heading", { name: "Library tracks" }).count(), 0);
  assert.deepEqual(remote, []);
});

test("#1992: a moved Library track can return focus to the same person or open Add without a file URL", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-host"; });
  const id = "a".repeat(64);
  const file = { id, name: "moved.cram", kind: "CRAM", location: "/allowed/moved.cram", size_bytes: 200, status: "ready" };
  await page.route(/\/v1\/library\?/, (route) => route.fulfill({
    json: { version: "fixture", people: [{ id: "local-person", name: "Local person", files: [file] }], unassigned: [] },
  }));
  await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));
  await page.route("**/api/viewer/open-context", (route) => route.fulfill({ json: { problem: "trackMissing" } }));
  await page.goto(`${url}/next/#person/local-person`);
  const button = page.getByRole("button", { name: "Open moved.cram in genome viewer" });
  await button.press("Enter");
  await page.getByRole("alert").getByText(/was moved/).waitFor();
  assert.equal(page.url(), `${url}/next/#person/local-person`);
  assert.equal(await page.locator("main iframe").count(), 0);
  const recovery = page.locator("main").getByRole("link", { name: "Add files" });
  assert.equal(await recovery.getAttribute("href"), "#add");
  await page.getByRole("button", { name: "Back to Local person" }).click();
  assert.equal(await button.evaluate((element) => element === document.activeElement), true);
  await page.getByRole("heading", { name: "Local person" }).waitFor();
});

test("#2064: an unindexed Library track opened from Genome viewer can open index repair", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-host"; });
  const file = {
    id: "b".repeat(64), name: "unindexed.bam", kind: "BAM", location: "/allowed/unindexed.bam",
    size_bytes: 200, status: "needs_fix", readiness: { index: "missing", coordinate_sorted: true },
  };
  await page.route(/\/v1\/library\?/, (route) => route.fulfill({
    json: { version: "fixture", people: [], unassigned: [file] },
  }));
  await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));
  await page.route("**/api/viewer/open-context", (route) => route.fulfill({ json: { problem: "indexMissing" } }));
  await page.goto(`${url}/next/#viewer`);
  await page.getByRole("button", { name: "Open unindexed.bam in genome viewer" }).click();
  await page.getByRole("button", { name: "Review index repair" }).click();
  const dialog = page.getByRole("dialog", { name: "Review fix" });
  await dialog.getByRole("button", { name: /Review missing index/ }).waitFor();
  assert.equal(new URL(page.url()).hash, "#viewer");
});

test("#2064: Viewer and person pages offer View for compressed VCFs only", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-host"; });
  const compressed = ["calls.vcf.gz", "typed.g.vcf.bgz"];
  const plain = ["calls.vcf", "typed.g.vcf"];
  const files = [...compressed, ...plain].map((name, index) => ({
    id: String(index).repeat(64), name, kind: "VCF", location: `/allowed/${name}`, size_bytes: 200, status: "ready",
  }));
  const reads = { id: "a".repeat(64), name: "reads.bam", kind: "BAM", location: "/allowed/reads.bam", size_bytes: 200, status: "ready" };
  const conversion = { id: "saved-conversion", op: "bam/to-cram", status: "succeeded", created: "2026-01-01" };
  const track = { id: "b".repeat(64), name: "converted.cram", kind: "CRAM", location: "/allowed/converted.cram",
    size_bytes: 100, status: "ready", job: conversion.id, person_sources_complete: true, source_ids: [reads.id] };
  await page.route(/\/v1\/library\?/, (route) => route.fulfill({
    json: { version: "fixture", people: [{ id: "local-person", name: "Local person", files: [...files, reads, track] }], unassigned: [] },
  }));
  await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: {
    jobs: new URL(route.request().url()).searchParams.get("source") === reads.location ? [conversion] : [],
  } }));
  await page.route(`**/v1/jobs/${conversion.id}`, (route) => route.fulfill({ json: {
    ...conversion, result: { outputs: [{ path: track.location }] },
  } }));
  for (const route of ["viewer", "person/local-person"]) {
    await page.goto(`${url}/next/#${route}`);
    for (const name of compressed) {
      await page.getByRole("button", { name: `Open ${name} in genome viewer`, exact: true }).waitFor();
    }
    for (const name of plain) {
      assert.equal(await page.getByRole("button", { name: `Open ${name} in genome viewer`, exact: true }).count(), 0);
    }
  }
  const row = page.getByRole("listitem").filter({ hasText: "CRAM conversion" });
  await row.getByRole("button", { name: "Open converted.cram in genome viewer" }).waitFor();
});

test("#2064: activating the current sidebar link closes the viewer without changing the route", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-host"; });
  const file = {
    id: "c".repeat(64), name: "reads.bam", kind: "BAM", location: "/allowed/reads.bam", size_bytes: 200, status: "ready",
  };
  await page.route(/\/v1\/library\?/, (route) => route.fulfill({
    json: { version: "fixture", people: [{ id: "local-person", name: "Local person", files: [file] }], unassigned: [] },
  }));
  await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));
  await page.route("**/api/viewer/open-context", (route) => route.fulfill({ json: { problem: "trackMissing" } }));
  for (const [hash, name] of [["#person/local-person", "Local person"], ["#viewer", "Genome viewer"]]) {
    const location = `${url}/next/${hash}`;
    await page.goto(location);
    const opener = page.getByRole("button", { name: "Open reads.bam in genome viewer" });
    await opener.click();
    await page.getByRole("alert").getByText(/was moved/).waitFor();
    const sidebarLink = page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name, exact: true });
    if (hash === "#viewer") await sidebarLink.press("Enter");
    else await sidebarLink.click();
    await opener.waitFor();
    assert.equal(page.url(), location);
    assert.equal(await opener.evaluate((element) => element === document.activeElement), true);
  }
});
