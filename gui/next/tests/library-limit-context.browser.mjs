import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { launchBrowser, assertMainFits } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

for (const mode of ["local", "access-only", "remote"]) {
  test(`incomplete library advice is usable for ${mode}`, async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 390, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          remote: mode === "remote",
          allowedRoots: ["/fixture"],
          allowedRootsAccessOnly: mode === "access-only",
          network: { consent: "deferred" },
          values: {},
        },
      })
    );
    const library = { people: [], unassigned: [], unlisted: [], truncated: true, version: "fixture" };
    await page.route("**/v1/library*", (route) => route.fulfill({ json: library }));
    await page.route("**/api/next/library", (route) => route.fulfill({ json: library }));
    await page.goto(`${url}/next/`);
    await page.locator("main > .page").getByText("Some people and files aren’t listed.", { exact: true }).waitFor();
    const link = page.locator("main > .page").locator('a[href="/next/settings#allowed-roots"]');
    if (mode === "local") {
      assert.equal(await link.count(), 1);
      assert.equal(
        await page.locator("main > .page").getByRole("button", { name: "New person", exact: true }).count(),
        1
      );
      assert.equal(await page.getByRole("link", { name: "Try an example", exact: true }).count(), 1);
      await assertMainFits(page);
      await page.getByRole("button", { name: "Search", exact: true }).click();
      const dialog = page.getByRole("dialog");
      const dialogBox = await dialog.boundingBox();
      const noticeBox = await dialog.locator(".library-notice").boundingBox();
      assert.ok(
        dialogBox &&
          noticeBox &&
          noticeBox.x > dialogBox.x &&
          noticeBox.x + noticeBox.width < dialogBox.x + dialogBox.width
      );
      await dialog.locator('a[href="/next/settings#allowed-roots"]').click();
      assert.equal(await dialog.count(), 0);
      await page.locator("#allowed-roots").waitFor();
      assert.equal(await page.locator("#allowed-roots").evaluate((el) => el === document.activeElement), true);
      assert.equal(
        await page.locator("main > .page").getByText("Some people and files aren’t listed.", { exact: true }).count(),
        0
      );
      for (const path of ["learn", "programs", "setup"]) {
        await page.goto(`${url}/next/${path}`);
        assert.equal(
          await page.locator("main > .page").getByText("Some people and files aren’t listed.", { exact: true }).count(),
          0
        );
      }
    } else {
      assert.equal(await link.count(), 0);
      const expected =
        mode === "remote"
          ? "Ask the person managing this Library to help find the missing files."
          : "Allow access only is on, so smaller allowed folders won’t change the My Genomes list; open the file directly in a tool.";
      assert.equal(await page.locator("main > .page").getByText(expected, { exact: true }).count(), 1);
    }
  });
}

test("missing task people and empty viewer inventories qualify absence", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.route("**/v1/library*", (route) =>
    route.fulfill({ json: { people: [], unassigned: [], unlisted: [], truncated: true, version: "fixture" } })
  );
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  const operations = ["qc/coverage", "ancestry/relate"];
  await page.route("**/v1/ops", (route) =>
    route.fulfill({ json: { ops: operations.map((op) => ({ op, kind: "job", summary: "Synthetic operation" })) } })
  );
  for (const op of operations) {
    await page.route(`**/v1/ops/${op}`, (route) =>
      route.fulfill({
        json: {
          op,
          kind: "job",
          summary: "Synthetic operation",
          certification: "Tested",
          command: "fixture",
          params:
            op === "qc/coverage"
              ? { required: ["input"], properties: { input: { type: "string", format: "path" } } }
              : {
                  required: ["inputs"],
                  properties: { inputs: { type: "array", items: { type: "string", format: "path" } } },
                },
        },
      })
    );
  }
  for (const route of [
    "tasks/missing-abcdef",
    "task/microarray/missing-abcdef",
    "viewer",
    "task/check?tool=coverage-sample",
    "task/relatives",
  ]) {
    await page.goto(`${url}/next/${route}`);
    await page.getByRole("status").filter({ hasText: "Not found among the listed people and files." }).waitFor();
    assert.equal(await page.getByText("This person isn’t available in the library.", { exact: true }).count(), 0);
    assert.equal(
      await page.getByText("No BAM, CRAM or VCF files are available in your Library.", { exact: true }).count(),
      0
    );
  }
});

test("Gene restores a saved selection without claiming an omitted file is gone", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  const raw = await readFile(new URL("../../resources/BuiltinStrings/strings.en.toml", import.meta.url), "utf8");
  const strings = Object.fromEntries(
    Array.from(raw.matchAll(/^"gene\.([^"]+)" = ("(?:\\.|[^"\\])*")/gm), ([, key, value]) => [key, JSON.parse(value)])
  );
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
    globalThis.sessionStorage.setItem(
      "wgse-next-gene:",
      JSON.stringify({
        draft: { gene: "BRCA1", person: "omitted-person", alignment: "omitted-file", vcf: "" },
        transcript: 0,
        filter: "all",
      })
    );
  });
  await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: { geneStrings: strings } } }));
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/v1/library*", (route) =>
    route.fulfill({ json: { people: [], unassigned: [], unlisted: [], truncated: true, version: "fixture" } })
  );
  await page.goto(`${url}/next/gene`);
  await page.getByRole("alert").filter({ hasText: "Not found among the listed people and files." }).waitFor();
  assert.equal(
    await page
      .getByText(
        "A saved Library selection is no longer available. Choose files again or inspect the reference alone.",
        { exact: true }
      )
      .count(),
    0
  );
});
