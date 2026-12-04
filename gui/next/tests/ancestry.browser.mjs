import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w5/", import.meta.url));

async function capture(page, name) {
  for (const theme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme: theme });
    await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
    await page.screenshot({ path: `${output}/${name}-${theme}.png`, animations: "disabled" });
  }
}

test("guided ancestry estimates a kit without claiming a haplogroup", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-speed", "3600", "--mock-guided"]);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const outbound = [];
  page.on("request", (request) => { if (!request.url().startsWith(`${url}/`)) outbound.push(request.url()); });

  await page.goto(`${url}/next/#ancestry`);
  const source = page.getByLabel("Made from");
  await source.fill("/data/fixture.txt");
  await page.getByText("From a kit, so less exact than from a genome").waitFor();
  assert.equal(await page.getByRole("button", { name: /Find .*haplogroup/ }).count(), 0);
  const [submitted] = await Promise.all([
    page.waitForResponse((response) =>
      response.url() === `${url}/v1/ops/qc/ancestry` && response.request().method() === "POST", { timeout: 10_000 }),
    page.getByRole("button", { name: "Estimate ancestry proportions" }).click(),
  ]);
  assert.equal(submitted.ok(), true, await submitted.text());
  assert.equal(submitted.request().postDataJSON().download, false);
  assert.match(submitted.request().postDataJSON().outdir, /^\/data\/WGSEv6\/ancestry-[a-f0-9-]+$/);
  await page.getByRole("link", { name: "View job" }).waitFor();
  await page.getByRole("cell", { name: "70%–90%" }).waitFor();
  await page.getByRole("cell", { name: "Not reported" }).waitFor();
  await page.getByText("Synthetic preview result").waitFor();
  assert.equal(await page.getByRole("button", { name: "Regional" }).count(), 0);
  await mkdir(output, { recursive: true });
  await capture(page, "ancestry-alex");

  await source.fill("/data/fixture.bcf");
  await page.getByRole("button", { name: "Find Y-DNA haplogroup" }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Find mtDNA haplogroup" }).count(), 0);
  await source.fill("/data/fixture.cram");
  await page.getByRole("button", { name: "Find mtDNA haplogroup" }).waitFor();
  assert.equal(await page.getByRole("table").count(), 0);
  await page.getByRole("button", { name: "Estimate ancestry proportions" }).click();
  await page.getByRole("button", { name: "Regional" }).click();
  await page.getByRole("rowheader", { name: "component c", exact: false }).waitFor();
  await capture(page, "ancestry");

  const library = await (await fetch(`${url}/v1/library`)).json();
  const assigned = library.people.find((person) => person.files.some((file) => file.status === "ready" && file.tag === "BAM" && file.path.startsWith("/")));
  await page.goto(`${url}/next/#ancestry/${encodeURIComponent(assigned.id)}`);
  await page.getByRole("heading", { name: `Ancestry and lineage for ${assigned.name}` }).waitFor();
  assert.equal(await page.getByRole("textbox", { name: "Local file path" }).count(), 0);
  assert.equal(await page.getByRole("combobox", { name: "Made from" }).locator('option[value=""]').count(), 0);
  await page.getByRole("link", { name: "Use a different file" }).click();
  await page.getByRole("heading", { name: "Ancestry and lineage", exact: true }).waitFor();
  await page.goto(`${url}/next/#ancestry/not-in-library`);
  await page.getByText("This person isn’t available in the library.").waitFor();
  assert.equal(await source.count(), 0);
  assert.deepEqual(outbound, []);
});

test("a completed lineage job excluded by source lookup remains in Jobs", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  const input = "/data/Alice/mixed.bam";
  const op = "lineage/mt-haplogroup";
  const id = "mixed-lineage";
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential"; });
  await page.route("**/v1/library?include_unlisted=1", (route) => route.fulfill({ json: {
    people: [{ id: "alice", name: "Alice", files: [
      { id: "mixed", location: input, name: "mixed.bam", kind: "BAM", size_bytes: 300, status: "ready" },
    ] }], unassigned: [],
  } }));
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route(`**/v1/ops/${op}`, (route) => route.fulfill({ json: route.request().method() === "GET"
    ? { op, params: { properties: {} } } : { id } }));
  await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
  await page.route(`**/v1/jobs/${id}`, (route) => route.fulfill({ json: {
    id, op, status: "succeeded", result: { metrics: { haplogroup: "H1a1" } },
  } }));

  await page.goto(`${url}/next/#ancestry/alice/mixed`);
  const maternal = page.getByRole("heading", { name: /Maternal line/ }).locator("..");
  await maternal.getByText("No saved lineage result matches this source.").waitFor();
  await maternal.getByRole("button", { name: "Find mtDNA haplogroup" }).click();
  await maternal.getByText("succeeded", { exact: true }).waitFor();
  await maternal.getByText("No saved lineage result matches this source.").waitFor();
  assert.equal(await maternal.getByText("H1a1", { exact: true }).count(), 0);
  assert.equal(await maternal.getByRole("link", { name: "View job" }).getAttribute("href"), `#jobs/${id}`);
});

test("#2091: a missing index blocks new tasks, not verified saved lineage", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage();
  const op = "lineage/y-haplogroup";
  const id = "verified-lineage";
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential"; });
  await page.route("**/v1/library?include_unlisted=1", (route) => route.fulfill({ json: {
    people: [{ id: "alice", name: "Alice", files: [
      { id: "reads", location: "/private/alice/sample.bam", name: "sample.bam", kind: "BAM",
        size_bytes: 300, status: "ready", folder: "alice", readiness: { index: "missing" } },
    ] }], unassigned: [],
  } }));
  await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [{ id, op, status: "succeeded" }] } }));
  await page.route(`**/v1/jobs/${id}`, (route) => route.fulfill({ json: {
    id, op, status: "succeeded", result: { metrics: { haplogroup: "J-ZS241", haplogroup_marker: "ZS241", qc_score: 0.9 },
      outputs: [{ path: "/private/alice/lineage.json" }] },
  } }));
  await page.goto(`${url}/next/#person/alice`);
  await page.getByRole("region", { name: "Ancestry and lineage results" }).getByText("J-ZS241", { exact: true }).waitFor();
  const result = page.getByRole("row").filter({ hasText: "J-ZS241" });
  await result.getByText(/Marker: ZS241.*Reported quality: 0.9/).waitFor();
  assert.equal(await result.getByText("lineage.json", { exact: true }).count(), 0);
  assert.equal(await page.getByRole("link", { name: "Ancestry and lineage", exact: true }).count(), 0);
  await page.locator("main").getByText("alice", { exact: true }).waitFor();
  assert.equal(await page.locator("main").getByText("/private/alice", { exact: false }).count(), 0);
});
