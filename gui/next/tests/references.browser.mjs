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
  assert.equal(await page.getByRole("row", { name: /hs38d1 .*Unknown/ }).count(), 1);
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
  await page.getByRole("table", { name: "Other reference genomes" }).getByRole("row", { name: /hs37d5 .*Unknown/ }).waitFor();

  status.referenceLibrary.exists = false;
  status.genomes[0].gziIndex = false;
  removalAllowed = false;
  await refresh.click();
  await page.getByText(/annotation library is unavailable/).waitFor();
  assert.match(await genome.innerText(), /Needs index/);
  assert.equal(await page.getByRole("table", { name: "Extra data for annotation" }).count(), 0);
});

test("#1993: reviewing a reference never starts a download until the user accepts", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-shell"; });

  const library = "/fixtures/reference";
  const row = { code: "tiny", file: "tiny.fa.gz", build: "GRCh38", status: "missing", size_bytes: 0 };
  const ftp = { ...row, code: "ftp-ref", file: "ftp.fa.gz", url: "ftp://public.example/ftp.fa.gz" };
  await page.route("**/api/next/references", (route) => route.fulfill({ json: {
    status: {
      referenceLibrary: { path: library, exists: true }, referenceGenomeLibrary: { available: true },
      genomes: [], annotations: {}, vepCache: { versions: [] },
    },
    listing: { genomes: [row, ftp] }, downloadsAvailable: true, removalAllowed: false,
  } }));
  let allowed = false;
  const approvals = [];
  await page.route("**/api/next/references/download", (route) => {
    const body = route.request().postDataJSON();
    assert.equal(body.id, "tiny");
    if (body.approval) {
      approvals.push(body.approval);
      return route.fulfill({ json: { job: { id: "request-job" } } });
    }
    return route.fulfill({ json: { consent: {
      mode: allowed ? "low" : "blocked", approval: allowed ? "new-ticket" : undefined,
      origins: ["https://public.example"], folders: [library], files: ["tiny.fa.gz"], downloadBytes: null,
    } } });
  });
  await page.goto(`${url}/next/#references?genome=tiny`);
  const review = page.getByRole("button", { name: "Download… for tiny" });
  const dialog = page.getByRole("dialog", { name: "Download tiny?" });
  const allow = dialog.getByRole("button", { name: "Allow and download" });
  await page.getByText("This download source isn’t supported in Next.").waitFor();
  assert.equal(await page.getByRole("button", { name: /Download.*for ftp-ref/ }).count(), 0);
  await review.click();
  await dialog.getByText("https://public.example", { exact: true }).waitFor();
  await dialog.getByText(library, { exact: true }).waitFor();
  await dialog.getByText(/Unknown. No size request/).waitFor();
  assert.equal(await allow.count(), 0);
  await page.keyboard.press("Escape");
  allowed = true;
  await review.click();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  assert.deepEqual(approvals, []);
  await review.click();
  await allow.click();
  await page.getByRole("link", { name: "Open Jobs", exact: true }).waitFor();
  assert.deepEqual(approvals, ["new-ticket"]);
});

test("#1993: fresh folders and known Library references lead to scoped download actions", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-shell"; });

  const library = "/fixtures/reference";
  const folders = [library, "/fixtures/genomes"];
  let state = "setup";
  const genome = (name, ref, build = "hg38") => ({ id: name, name, kind: "BAM", build, ref, size_bytes: 50, status: "ready" });
  await page.route("**/v1/library*", (route) => route.fulfill({ json: {
    people: [
      { id: "r", name: "Reginald", files: [genome("first.bam", "hs38")] },
      { id: "h", name: "Helen", files: [genome("second.bam", "hs38")] },
      { id: "g", name: "Gordon", files: [genome("gordon.bam", "hs37d5")] },
      { id: "a", name: "Alex", files: [genome("Nebula BAM", "hs38d1"), genome("build-only.bam", undefined)] },
    ], unassigned: [],
  } }));
  await page.route("**/api/next/references", (route) => route.fulfill({ json: {
    status: {
      referenceLibrary: { path: library, exists: state === "ready" }, referenceGenomeLibrary: { available: state === "ready" },
      genomes: state === "ready" ? [{ name: "hs38.fa.gz", sizeBytes: 3_100_000_000, faiIndex: true, gziIndex: true }] : [],
      annotations: {}, vepCache: { versions: [] },
    },
    listing: { genomes: [
      { code: "hs38", file: "hs38.fa.gz", build: "hg38", status: state === "ready" ? "installed" : "unknown" },
      { code: "hs37d5", file: "hs37d5.fa.gz", build: "hg19", status: state === "ready" ? "incomplete" : "unknown" },
      { code: "hs38d1", file: "hs38d1.fa.gz", build: "hg38", status: "missing", remote_bytes: 1_000_000_000 },
      { code: "hg19", file: "hg19.fa.gz", build: "hg19", status: "missing" },
    ] }, downloadsAvailable: true, removalAllowed: false,
    folders: { state, canCreate: state === "setup", missing: state === "ready" ? [] : folders, disk: "Fixture Disk" },
  } }));
  await page.route("**/api/next/references/folders/create", (route) => {
    assert.deepEqual(route.request().postDataJSON(), { confirmed: true, expected: folders });
    state = "ready";
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto(`${url}/next/#references`);
  const create = page.getByRole("button", { name: "Create reference folders" });
  await page.getByText("Reference folders aren’t set up yet.").waitFor();
  assert.equal(await page.getByText(/reconnect it/).count(), 0);
  await create.click();

  const needed = page.getByRole("region", { name: "Reference genomes your files need" });
  await needed.getByText(/Used by Reginald and Helen/).waitFor();
  await needed.getByText("Needed by Alex · Nebula BAM").waitFor();
  assert.equal(await needed.getByText(/build-only/).count(), 0);
  await needed.getByText("Interrupted", { exact: true }).waitFor();
  await needed.getByRole("button", { name: "Resume… for hs37d5" }).waitFor();
  await needed.getByRole("button", { name: "Download 1 GB for hs38d1" }).waitFor();
  await page.getByText(/3.1 GB of reference genomes installed on Fixture Disk/).waitFor();
  const other = page.getByRole("table", { name: "Other reference genomes" });
  await other.getByRole("row", { name: /hg19 .*Early Dante|hg19 .*early Dante/ }).getByText("Unknown").waitFor();
  assert.equal(await other.getByText("hs38d1", { exact: true }).count(), 0);

  state = "unavailable";
  await page.getByRole("button", { name: "Refresh" }).click();
  await page.getByText(/reconnect it and refresh/).waitFor();
  assert.equal(await create.count(), 0);
});

test("#2060: resuming a reference from References links the interrupted attempt and locks Jobs during submission", {
  timeout: 45_000,
}, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-shell"; });

  const library = "/fixtures/reference";
  const parent = {
    id: "reference-interrupted", op: "ref/library", lane: "download", status: "interrupted",
    created: "2026-01-01", started: "2026-01-01", output_count: 0,
    reference_download: { code: "tiny", library },
    error: { message: "Original reference interruption" },
  };
  let jobs = [parent, {
    ...parent, id: "other-library", created: "2026-01-02",
    reference_download: { code: "tiny", library: "/fixtures/elsewhere" },
    error: { message: "Unrelated reference interruption" },
  }, {
    ...parent, id: "queued-cancellation", created: "2026-01-03", status: "cancelled",
    started: undefined, error: undefined,
  }];
  const row = { code: "tiny", file: "tiny.fa.gz", build: "GRCh38", status: "incomplete", size_bytes: 12 };
  await page.route("**/api/next/references", (route) => route.fulfill({ json: {
    status: {
      referenceLibrary: { path: library, exists: true }, referenceGenomeLibrary: { available: true },
      genomes: [], annotations: {}, vepCache: { versions: [] },
    },
    listing: { genomes: [row] }, downloadsAvailable: true, removalAllowed: false,
  } }));
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs } }));
  const sent = Promise.withResolvers();
  const finish = Promise.withResolvers();
  let submissions = 0;
  let standalone = 0;
  await page.route("**/api/next/references/download", (route) => {
    standalone += 1;
    return route.fulfill({ status: 500 });
  });
  await page.route("**/v1/jobs/*/rerun", async (route) => {
    assert.match(route.request().url(), /\/reference-interrupted\/rerun$/);
    const body = route.request().postDataJSON();
    assert.equal(body.resume, true);
    if (!body.approval) return route.fulfill({ status: 409, json: { consent: {
      mode: "low", approval: "resume-ticket", origins: ["https://public.example"], files: ["tiny.fa.gz"], folders: [library],
    } } });
    submissions += 1;
    assert.equal(body.approval, "resume-ticket");
    sent.resolve();
    await finish.promise;
    const child = { ...parent, id: "reference-resumed", status: "succeeded", rerun_of: parent.id, error: undefined };
    jobs = [...jobs, child];
    row.status = "installed";
    await route.fulfill({ status: 202, json: child });
  });
  await page.goto(`${url}/next/#references`);
  await page.getByRole("button", { name: "Resume… for tiny" }).click();
  const dialog = page.getByRole("dialog", { name: "Resume this public download?" });
  await dialog.getByText(library, { exact: true }).waitFor();
  assert.equal(submissions, 0);
  await dialog.getByRole("button", { name: "Allow and resume" }).click();
  await sent.promise;
  try {
    await page.evaluate(() => { globalThis.location.hash = "jobs"; });
    const needs = page.getByRole("region", { name: "Needs you" });
    const original = needs.getByRole("article").filter({ hasText: "Original reference interruption" });
    await original.waitFor();
    await original.getByText("Sending rerun request…").waitFor();
    assert.equal(await original.getByRole("button", { name: "Resume download…" }).count(), 0);
    assert.equal(submissions, 1);
    assert.equal(standalone, 0);
    finish.resolve();
    await original.waitFor({ state: "hidden" });
    await page.getByRole("region", { name: "History" }).getByText("Original reference interruption").waitFor();
    await needs.getByText("Unrelated reference interruption").waitFor();
  } finally { finish.resolve(); }
});
