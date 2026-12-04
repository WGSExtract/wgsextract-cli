import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("#1993: relatedness links restore three Library people and preflight accepts a browsed sketch separately", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 900, height: 900 } });
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-host"; });
  const file = (id, name, kind) => ({ id, name, kind, location: `/allowed/${name}`, status: "ready", size_bytes: 20 });
  const people = [
    { id: "child", name: "Child", relationship: "son", files: [
      { ...file("cram", "child.cram", "CRAM"), readiness: { index: "present" } }, file("calls", "child.vcf.gz", "VCF"),
    ] },
    { id: "father", name: "Father", relationship: "father", files: [file("bam", "father.bam", "BAM")] },
    { id: "mother", name: "Mother", relationship: "mother", files: [file("vcf", "mother.vcf.gz", "VCF")] },
    { id: "kit", name: "Kit owner", files: [file("chip", "kit.txt", "KIT")] },
  ];
  await page.route(/\/v1\/library(\?|$)/, (route) => route.fulfill({ json: { people, unassigned: [] } }));
  await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [{ op: "qc/relate", kind: "job" }] } }));
  await page.route("**/v1/ops/qc/relate", (route) => route.fulfill({ json: {
    op: "qc/relate", kind: "job", params: { required: ["inputs"], properties: {
      inputs: { type: "array", items: { type: "string", format: "path" } },
      ped: { type: ["string", "null"], format: "path", "x-ui-label": "Pedigree file" },
      pedigree_records: { type: "array", items: { type: "string" } },
    } },
  } }));
  await page.route(/\/v1\/browse\?/, (route) => {
    const query = new URL(route.request().url()).searchParams;
    return route.fulfill({ json: query.has("root") ? { folder: "/allowed", entries: [] }
      : { entries: [{ kind: "directory", root: "root", path: "", name: "Allowed", absolute: "/allowed" }] } });
  });
  const estimates = [];
  await page.route("**/v1/estimate", (route) => {
    estimates.push(route.request().postDataJSON().params);
    return route.fulfill({ json: { ready: true, steps: ["Compare relatedness"], diagnostics: [], uncertainty: [] } });
  });

  await page.goto(`${url}/next/#tools/relatedness?person=child&file=cram`);
  const checkbox = (name) => page.getByRole("checkbox", { name, exact: true });
  await page.getByText("1 file selected", { exact: true }).waitFor();
  assert.ok(await checkbox("Child").isChecked());
  assert.ok(await checkbox("Kit owner").isDisabled());
  await page.getByText(/Only DNA-test files/).waitFor();
  await page.getByRole("button", { name: "Check inputs" }).click();
  await page.getByRole("alert").getByText(/Select at least two samples/).waitFor();
  assert.equal(estimates.length, 0);
  await checkbox("Father").press("Space");
  await checkbox("Mother").check();
  await page.getByRole("combobox", { name: "Change file for Child" }).selectOption("calls");
  const link = page.url();
  assert.doesNotMatch(link, /allowed|vcf\.gz/);
  await page.reload();
  await page.getByText("3 files selected", { exact: true }).waitFor();
  assert.ok(await checkbox("Child").isChecked() && await checkbox("Father").isChecked() && await checkbox("Mother").isChecked());

  await checkbox("Compare with family roles from your Library").check();
  await page.getByRole("row", { name: "Child Father Mother Unknown (0)" }).waitFor();
  await page.getByRole("button", { name: "Check inputs" }).click();
  await page.getByText("Compare relatedness", { exact: true }).waitFor();
  assert.deepEqual(estimates[0].inputs, ["/allowed/child.vcf.gz", "/allowed/father.bam", "/allowed/mother.vcf.gz"]);
  assert.deepEqual(estimates[0].pedigree_records, ["1,2,3,0", "2,0,0,0", "3,0,0,0"]);

  await page.getByRole("button", { name: "Add a file…" }).click();
  const picker = page.getByRole("dialog", { name: "Choose input file" });
  await picker.getByRole("button", { name: "Allowed", exact: true }).click();
  await picker.getByRole("textbox", { name: "File name" }).fill("cousin.somalier");
  await picker.getByRole("button", { name: "Use this file name" }).click();
  await page.getByText("4 files selected", { exact: true }).waitFor();
  assert.equal(page.url(), link);
  await page.getByRole("button", { name: "Check inputs" }).click();
  await page.getByText("Compare relatedness", { exact: true }).waitFor();
  assert.equal(estimates.at(-1).inputs.at(-1), "/allowed/cousin.somalier");
  await assertMainFits(page);

  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await page.reload();
  await page.getByText("0 files selected", { exact: true }).waitFor();
  assert.equal(await checkbox("Child").isChecked(), false);
  await page.getByRole("button", { name: "Select all", exact: true }).click();
  await page.getByText("3 files selected", { exact: true }).waitFor();
});
