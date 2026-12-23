import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
import { withPausedPollClock } from "./poll-clock.mjs";

const notice = "Some people and files aren’t listed. The Library stopped after listing 2,000 files.";

test("Library limit notice survives refresh, qualifies search, and clears for a complete scan", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1000, height: 720 } });
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  let truncated = true;
  let phase = "Initial";
  await page.route("**/v1/library*", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "a".repeat(32),
            name: `Synthetic ${phase}`,
            files: Array.from({ length: 2000 }, (_, i) => ({
              id: String(i).padStart(64, "0"),
              name: `reads-${i}.fastq`,
              kind: "FASTQ",
              size_bytes: 20,
              status: "ready",
              sex_pending: true,
            })),
          },
        ],
        unassigned: [],
        unlisted: [],
        version: "test",
        truncated,
      },
    })
  );
  await withPausedPollClock(page, 10_000, async () => {
    await page.goto(`${url}/next/`);
    await page.getByRole("table", { name: "Library", exact: true }).waitFor();
    const status = page.locator("main").getByRole("status").filter({ hasText: notice });
    assert.equal(await status.count(), 1);
    assert.equal(await status.textContent(), notice);
    const original = await status.elementHandle();
    phase = "Refreshed";
    await page.clock.fastForward(3000);
    await page
      .getByRole("table", { name: "Library", exact: true })
      .getByRole("link", { name: "Synthetic Refreshed", exact: true }) // locator-guard: dynamic — synthetic fixture name
      .waitFor(); // locator-guard: dynamic — refresh fixture name
    assert.equal(await original.evaluate((node) => node.isConnected && node.textContent), notice);
    await page.getByRole("button", { name: "Search", exact: true }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("searchbox").fill("unlisted-person");
    assert.equal(await dialog.getByText(notice, { exact: true }).count(), 1);
    assert.equal(
      await dialog.getByRole("status").filter({ hasText: "Not found among the listed people and files." }).count(),
      1
    );
    await page.keyboard.press("Escape");
    // Exercise an additional unchanged refresh without tying assertions to a request count.
    const extraRefresh = page.waitForResponse((response) => new URL(response.url()).pathname === "/v1/library");
    await page.clock.fastForward(3000);
    await (await extraRefresh).finished();
    await page
      .getByRole("table", { name: "Library", exact: true })
      .getByRole("link", { name: "Synthetic Refreshed", exact: true }) // locator-guard: dynamic — synthetic fixture name
      .waitFor(); // locator-guard: dynamic — refresh fixture name
    truncated = false;
    phase = "Complete";
    await page.clock.fastForward(3000);
    await page
      .getByRole("table", { name: "Library", exact: true })
      .getByRole("link", { name: "Synthetic Complete", exact: true }) // locator-guard: dynamic — synthetic fixture name
      .waitFor(); // locator-guard: dynamic — refresh fixture name
    assert.equal(await page.getByText(notice, { exact: true }).count(), 0);
    await original.dispose();
  });
});

test("an incomplete empty scan does not claim an empty Library or missing person or picker files", async (t) => {
  const url = await startPreview(t, ["--mock-guided"]);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  let people = [];
  await page.route(`${url}/v1/library*`, (route) =>
    route.fulfill({
      json: {
        people,
        unassigned: [],
        unlisted: [],
        truncated: true,
        version: "test",
      },
    })
  );
  await page.goto(`${url}/next/`);
  const emptyNotice = "Some people and files aren’t listed. The Library stopped before it listed any files.";
  await page.locator("main").getByRole("status").filter({ hasText: emptyNotice }).waitFor();
  assert.equal(await page.getByText("Add your first genome", { exact: true }).count(), 0);
  await page.goto(`${url}/next/people/not-listed-abcdef`);
  await page.getByText("Not found among the listed people and files.", { exact: true }).waitFor();
  people = [
    {
      id: "synthetic",
      name: "Synthetic Person",
      files: [{ id: "source", name: "reads.cram", path: "/data/reads.cram", tag: "CRAM", status: "ready", size_gb: 1 }],
    },
  ];
  await page.goto(`${url}/next/task/microarray`);
  await page.getByRole("region", { name: "Source file" }).getByRole("button", { name: "Choose from Library…" }).click();
  const dialog = page.getByRole("dialog", { name: "Choose a person and file" });
  await dialog.waitFor();
  assert.equal(await dialog.getByText(notice.replace("2,000 files", "1 file"), { exact: true }).count(), 1);
  await dialog.getByRole("searchbox").fill("not-listed-file");
  assert.equal(
    await dialog.getByRole("status").filter({ hasText: "Not found among the listed people and files." }).count(),
    1
  );
});
