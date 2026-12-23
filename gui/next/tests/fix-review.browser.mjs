import assert from "node:assert/strict";
import test from "node:test";
import repairOperations from "./fixtures/repair-operations.json" with { type: "json" };
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const person = { id: "repair-person", name: "Synthetic sample" };
const file = {
  id: "unsorted-variants",
  name: "unsorted #1 % + ü.vcf",
  location: "/fixture/unsorted #1 % + ü.vcf",
  kind: "VCF",
  size_bytes: 200,
  status: "needs_fix",
  readiness: { index: "missing", index_blocker: "Positions are out of order.", coordinate_sorted: false },
};

async function openLibrary(t, source, assigned, review = true) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  page.setDefaultTimeout(12_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fix-review-test";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, useNamesInLinks: true, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/v1/library?*", (route) =>
    route.fulfill({
      json: {
        version: "fixture",
        people: [{ ...person, files: assigned ? [source] : [] }],
        unassigned: assigned ? [] : [source],
      },
    })
  );
  await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/ops", (route) =>
    route.fulfill({
      json: {
        ops: ["reads/sort", "reads/index", "vcf/sort", "vcf/index", "vcf/compress"].map((op) => ({ op, kind: "job" })),
      },
    })
  );
  await page.route("**/v1/ops/**", (route) => {
    const op = new URL(route.request().url()).pathname.slice("/v1/ops/".length);
    return route.fulfill({ json: repairOperations[op] });
  });
  await page.route("**/v1/estimate", (route) =>
    route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
  );
  await page.goto(`${url}/next/`);
  if (review) await page.locator(".library-notice").getByRole("button", { name: "Review fix", exact: true }).click();
  return page;
}

for (const assigned of [true, false]) {
  for (const kind of ["VCF", "BAM", "CRAM"]) {
    test(
      `#3015: FixReview opens ${assigned ? "person-owned" : "unassigned"} ${kind} sorting with its source`,
      { timeout: 45_000 },
      async (t) => {
        const source = { ...file, kind, name: file.name.replace("vcf", kind.toLowerCase()) };
        const page = await openLibrary(t, source, assigned);
        const review = page.getByRole("dialog", { name: "Review fix", exact: true });
        const link = review.getByRole("link", { name: "Sort & index", exact: true });
        const target = new URL(await link.getAttribute("href"), page.url());
        assert.equal(target.pathname.split("/")[4], assigned ? `synthetic-sample-${slugFor(person.id)}` : "unassigned");
        assert.equal(target.searchParams.get("op"), kind === "VCF" ? "vcf/sort" : "reads/sort");
        // A real anchor must remain focusable and activate with Enter, not only a pointer click.
        await link.focus();
        await link.and(page.locator(":focus")).waitFor();
        await page.keyboard.press("Enter");
        await page.waitForURL(target.href);
        await page
          .locator(`input[type=radio][value="${kind === "VCF" ? "vcf/sort" : "reads/sort"}"]:checked`)
          .waitFor();
        const selection = page.getByRole("region", { name: "Source", exact: true });
        await selection.getByText(source.name, { exact: true }).waitFor();
        await selection.getByRole("button", { name: "Change", exact: true }).click();
        assert.equal(
          await selection.getByRole("combobox", { name: "Library file", exact: true }).inputValue(),
          source.id
        );
      }
    );
  }
}

for (const [kind, op, label] of [
  ["BAM", "reads/sort", "Open sort repair"],
  ["CRAM", "reads/sort", "Open sort repair"],
  ["VCF", "vcf/sort", "Review VCF sort"],
  ["VCF", "vcf/compress", "Review compression"],
]) {
  test(`#3015: FixReview server hint ${op} keeps the ${kind} owner and file`, { timeout: 45_000 }, async (t) => {
    const source = {
      ...file,
      kind,
      readiness: { ...file.readiness, repairs: [{ op, path: file.location, params: { input: file.location } }] },
    };
    const page = await openLibrary(t, source, true);
    const link = page.getByRole("dialog", { name: "Review fix" }).getByRole("link", { name: label, exact: true });
    await link.click();
    await page.locator(`input[type=radio][value="${op}"]:checked`).waitFor();
    const target = new URL(page.url());
    assert.equal(target.pathname.split("/")[4], `synthetic-sample-${slugFor(person.id)}`);
    assert.equal(target.searchParams.get("op"), op);
    const selection = page.getByRole("region", { name: "Source", exact: true });
    await selection.getByText(source.name, { exact: true }).waitFor();
    await selection.getByRole("button", { name: "Change", exact: true }).click();
    assert.equal(await selection.getByRole("combobox", { name: "Library file", exact: true }).inputValue(), source.id);
  });
}

async function openIntake(t, source, assignedSource = () => source) {
  const page = await openLibrary(t, source, false, false);
  let registered = false;
  await page.route("**/v1/library?*", (route) =>
    route.fulfill({
      json: {
        version: registered ? "assigned" : "fixture",
        people: [{ ...person, files: registered ? [assignedSource()] : [] }],
        unassigned: registered ? [] : [source],
      },
    })
  );
  await page.route("**/v1/library/register", (route) => {
    assert.equal(route.request().postDataJSON().person_id, person.id);
    registered = true;
    return route.fulfill({ json: { person_id: person.id, file_id: source.id, version: "assigned" } });
  });
  await page.goto(new URL(`/next/add/file/${slugFor(source.id)}`, page.url()).href);
  await page.getByLabel("Whose is it?").selectOption(person.id);
  await page.getByRole("button", { name: "Add file", exact: true }).click();
  await page.getByRole("link", { name: "Open Synthetic sample", exact: true }).waitFor();
  return page;
}

const intakeSource = {
  ...file,
  selection: { root: "fixture", path: file.name, file_version: file.id },
};

test(
  "#3015: AddGenome receipt index diagnostics open Sort VCF with the newly assigned source",
  { timeout: 45_000 },
  async (t) => {
    const source = { ...intakeSource, readiness: { index: "missing" } };
    const page = await openIntake(t, source);
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: {
          ready: false,
          steps: [],
          uncertainty: [],
          diagnostics: [
            {
              code: "variant_unsorted",
              severity: "error",
              message: "Positions are out of order.",
              repair: {
                op: "vcf/sort",
                path: source.location,
                params: { input: source.location, new_copy: true },
              },
            },
          ],
        },
      })
    );
    await page.getByRole("button", { name: "Review missing index…", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Create index", exact: true }).click();
    await page.getByRole("dialog").getByRole("link", { name: "Review VCF sort", exact: true }).press("Enter");
    await page.locator('input[type=radio][value="vcf/sort"]:checked').waitFor();
    assert.equal(new URL(page.url()).pathname.split("/")[4], `synthetic-sample-${slugFor(person.id)}`);
    const selection = page.getByRole("region", { name: "Source", exact: true });
    await selection.getByText(source.name, { exact: true }).waitFor();
    await selection.getByRole("button", { name: "Change", exact: true }).click();
    assert.equal(await selection.getByRole("combobox", { name: "Library file", exact: true }).inputValue(), source.id);
  }
);

test("#3003: intake keeps the sort receipt and job link after Library readiness changes", async (t) => {
  const source = { ...intakeSource, readiness: { index: "missing", quick_sort: true, coordinate_sorted: false } };
  let finished = false;
  const page = await openIntake(t, source, () =>
    finished ? { ...source, build: "GRCh38", readiness: { index: "missing" } } : source
  );
  const id = "intake-sort-job";
  await page.route("**/v1/ops/vcf/sort", (route) => {
    assert.deepEqual(route.request().postDataJSON(), { input: source.location, new_copy: true });
    return route.fulfill({ status: 202, json: { id } });
  });
  await page.route("**/api/next/jobs?detail=1*", (route) =>
    route.fulfill({
      json: {
        jobs: finished
          ? [{ id, op: "vcf/sort", kind: "job", status: "succeeded", finished: "2099-01-01T00:00:00Z" }]
          : [],
      },
    })
  );
  const main = page.getByRole("main");
  await main.getByRole("button", { name: "Sort and index…", exact: true }).click();
  const confirm = page.getByRole("dialog", { name: "Sort and index this VCF?", exact: true });
  await confirm.getByRole("button", { name: "Sort and index", exact: true }).click();
  const receipt = main.getByRole("status").filter({ has: page.locator(`a[href="/next/jobs/${id}"]`) });
  await receipt.waitFor();
  assert.match(await receipt.innerText(), /Sort and index queued\./);

  finished = true;
  await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
  // The new build in the intake row confirms the refreshed snapshot has been rendered.
  await main.getByText("GRCh38", { exact: true }).waitFor();
  assert.match((await receipt.allTextContents()).join(" "), /Sort and index queued\./);
  assert.equal(
    await receipt.getByRole("link", { name: "View job", exact: true }).getAttribute("href"),
    `/next/jobs/${id}`
  );
});

test("#3015: FixReview FASTQ links retain the person and file", { timeout: 45_000 }, async (t) => {
  const source = { ...file, kind: "FASTQ", name: "reads # % + ü.fastq", readiness: { fastq_uncompressed: true } };
  const page = await openLibrary(t, source, true);
  const review = page.getByRole("dialog", { name: "Review fix" });
  for (const [label, op] of [
    ["Merge FASTQ files", "reads/merge"],
    ["Align FASTQ", "reads/align"],
  ]) {
    const link = review.getByRole("link", { name: label, exact: true });
    const target = new URL(await link.getAttribute("href"), page.url());
    assert.equal(target.pathname.split("/")[4], `synthetic-sample-${slugFor(person.id)}`);
    assert.ok(target.pathname.endsWith(`-${slugFor(source.id)}`));
    assert.equal(target.searchParams.get("op"), op);
  }
});
