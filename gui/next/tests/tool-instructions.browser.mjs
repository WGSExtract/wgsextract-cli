import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
const { toolTaskHref } = await import("../src/tasks/routes.ts");

for (const op of ["inspect", "inspect/build"]) {
  test(`#2907 C4: ${op} keeps the equal localized summary once and the full lesson reachable`, async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ colorScheme: "light" });
    t.after(() => page.close());
    await page.goto(`${url}${toolTaskHref("file-info", { op })}`);
    const form = page.locator("main");
    await form.locator(".summary").waitFor();
    const summary = await form.locator(".summary").textContent();
    const disclosure = form
      .locator("details")
      .filter({ has: page.locator("summary", { hasText: "What is this for?" }) });
    if (await disclosure.count()) await disclosure.locator("summary").click();
    assert.equal(await form.getByText(summary, { exact: true }).count(), 1);
    assert.equal(await disclosure.count(), 0);
    assert.equal(
      await form.getByRole("link", { name: "Read the lesson", exact: true }).getAttribute("href"),
      "/next/learn/sequencing/quality"
    );
  });
}

test("#2907 C4: additional lesson content still has its explanatory disclosure", async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage();
  t.after(() => page.close());
  await page.goto(`${url}${toolTaskHref("coverage")}`);
  const disclosure = page.locator("details").filter({ has: page.locator("summary", { hasText: "What is this for?" }) });
  await disclosure.locator("summary").click();
  assert.equal(await disclosure.getByRole("link", { name: "Read the lesson", exact: true }).isVisible(), true);
  assert.ok((await disclosure.locator("p").first().textContent()).length > 0);
});

test("#2907 C16: HIrisPlex-S full options keeps one introduction, its lesson and its disclosure", async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage();
  t.after(() => page.close());
  await page.goto(`${url}${toolTaskHref("hirisplex-s", { op: "report/hirisplex-s" })}`);
  const main = page.getByRole("main");
  const disclosure = main.locator(".tool-caveat");
  await disclosure.waitFor();
  const introduction = "Make a CSV for the Erasmus MC colour prediction calculator.";
  assert.equal(await main.getByText(introduction, { exact: true }).count(), 1);
  assert.equal(await main.locator(".task-tool .summary").count(), 0);
  assert.equal(
    await disclosure.textContent(),
    "WGS Extract creates the file locally and never sends it. To use the calculator, upload the CSV yourself at hirisplex.erasmusmc.nl. Uploading it shares the genotypes in the file with Erasmus MC."
  );
  const lesson = main
    .locator("details.tool-disclosure")
    .filter({ has: page.locator("summary", { hasText: "What is this for?" }) });
  await lesson.locator("summary").click();
  assert.equal(
    await lesson.locator("p").first().textContent(),
    "Writes a CSV formatted for Erasmus MC’s HIrisPlex-S web calculator. WGS Extract makes no prediction and sends nothing unless you upload the CSV yourself."
  );
  assert.equal(
    await lesson.getByRole("link", { name: "Read the lesson", exact: true }).getAttribute("href"),
    "/next/learn/files"
  );
});

const person = { id: "a".repeat(32), name: "Mina" };
const file = {
  id: "1".repeat(64),
  name: "mina.vcf.gz",
  kind: "VCF",
  location: "/fixture/mina.vcf.gz",
  build: "hg38",
  size_bytes: 1000,
  status: "ready",
};

for (const [slug, available] of [
  ["vep", true],
  ["vep", false],
  ["scores", true],
  ["scores", false],
]) {
  test(`#2907 C8: ${slug} has one reference action when readiness is ${available ? "visible" : "absent"}`, async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ colorScheme: "light" });
    t.after(() => page.close());
    await page.route(/\/(?:v1|api\/next)\/library(?:\?.*)?$/, (route) =>
      route.fulfill({ json: { people: [{ ...person, files: [file] }], unassigned: [] } })
    );
    await page.route("**/api/next/references", (route) =>
      available
        ? route.fulfill({
            json: {
              status: {
                genomes: [],
                annotations: { gnomad: { hg38: { installed: true } } },
                vepCache: { engine: "ensembl", versions: ["115_GRCh38"] },
              },
              listing: { genomes: [] },
            },
          })
        : route.fulfill({ status: 500, json: { error: "Unavailable" } })
    );
    await page.goto(`${url}${toolTaskHref(slug, { person, file })}`);
    const form = page.locator("main");
    await form.locator(".offline").waitFor();
    if (slug === "scores") {
      assert.equal(await form.locator(".reference-readiness").count(), 0);
      assert.equal(await form.locator(".offline a").count(), 1);
      await form.getByRole("checkbox", { name: /^gnomAD frequencies/ }).check();
    }
    if (available) await form.locator(".reference-readiness").waitFor();
    assert.equal(await form.locator(".offline a, .reference-readiness a").count(), 1);
    assert.equal(await form.locator(".offline a").count(), available ? 0 : 1);
    assert.match(await form.locator(".offline").textContent(), /Missing reference data is reviewed before downloading/);
    if (slug === "scores") {
      await form.getByRole("checkbox", { name: /^gnomAD frequencies/ }).uncheck();
      assert.equal(await form.locator(".reference-readiness").count(), 0);
      assert.equal(await form.locator(".offline a").count(), 1);
    }
  });
}

test("a linked file's form waits for the Library, so its replacement can't discard early choices", async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage({ colorScheme: "light" });
  t.after(() => page.close());
  const library = Promise.withResolvers();
  t.after(() => library.resolve());
  await page.route(/\/(?:v1|api\/next)\/library(?:\?.*)?$/, async (route) => {
    await library.promise;
    await route.fulfill({ json: { people: [{ ...person, files: [file] }], unassigned: [] } });
  });
  await page.goto(`${url}${toolTaskHref("scores", { person, file })}`);
  const form = page.locator("main");
  const choice = form.getByRole("checkbox", { name: /^gnomAD frequencies/ });
  await form.getByText("Loading tasks…", { exact: true }).waitFor();
  const early = await choice.waitFor({ timeout: 1000 }).then(
    () => true,
    () => false
  );
  library.resolve();
  await choice.waitFor();
  assert.equal(early, false);
  await choice.check();
  assert.equal(await form.locator(".offline a").count(), 1);
  assert.equal(await choice.isChecked(), true);
});

test("#3243: a completed job and Library refresh keep the linked scores selection", async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage();
  t.after(() => page.close());
  const jobs = Promise.withResolvers();
  t.after(() => jobs.resolve());
  // The accent marks the refreshed snapshot without changing the route slug.
  const updatedName = "Mína";
  let name = person.name;
  await page.route("**/v1/jobs?detail=1", async (route) => {
    await jobs.promise;
    const finished = new Date().toISOString();
    name = updatedName;
    await route.fulfill({
      json: { jobs: [{ id: "background-job", op: "reads/index", status: "succeeded", created: finished, finished }] },
    });
  });
  await page.route("**/v1/library", (route) =>
    route.fulfill({ json: { people: [{ ...person, name, files: [file] }], unassigned: [] } })
  );
  await page.route("**/api/next/references", (route) => route.fulfill({ status: 500, json: { error: "Unavailable" } }));
  await page.goto(`${url}${toolTaskHref("scores", { person, file })}`);
  const form = page.locator("main");
  const choice = form.getByRole("checkbox", { name: /^gnomAD frequencies/ });
  await choice.check();
  const original = await choice.elementHandle();
  assert.equal(await form.locator(".offline a").count(), 1);
  jobs.resolve();
  await form.getByText(updatedName, { exact: true }).first().waitFor();
  assert.equal(await choice.isChecked(), true, "the selected score survived the refresh");
  assert.equal(await original.evaluate((input) => input.isConnected), true, "the form stayed mounted");
  assert.equal(await form.locator(".offline a").count(), 1);
});
