import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const workspace = "/fixture/workspace";
const config = `${workspace}/config.toml`;
const shots = fileURLToPath(new URL("../../../out/next-settings/browser/", import.meta.url));
const folders = [
  ["output_directory", "Outputs"],
  ["temp_directory", "Temporary work"],
  ["mygenomes_library", "My Genomes library"],
  ["reference_library", "Reference Data library"],
  ["reference_genome_library", "Reference Genome library"],
  ["log_dir", "Log directory"],
];

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function withPage(browser, options, fn) {
  const page = await browser.newPage(options);
  try {
    return await fn(page);
  } finally {
    await page.close();
  }
}

async function configureSettingsPage(page, values) {
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        workspace,
        bundleWorkspace: "/fixture/app",
        path: config,
        target: config,
        workspaceRevision: "test-move",
        displayPath: "{{usersWorkspace}}/config.toml",
        allowedRoots: [`${workspace}/samples`],
        allowedRootLabels: ["{{usersWorkspace}}/samples"],
        values: { keep_awake: false, ...values },
        ui: "next",
        network: { mode: "full", consent: "accepted", allowUpdateChecks: false },
      },
    })
  );
}

async function settingsPage(t, values, locale = "en-US") {
  const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 }, locale });
  await configureSettingsPage(page, values);
  return { page, url, engine: browser.browserType().name() };
}

test("#2009: Settings resolves config and folder access paths in every language", { concurrency: 4 }, async (t) => {
  const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);
  await runConcurrent(
    ["en-US", "de", "fr", "pt-BR"].map((locale) =>
      t.test(locale, async () => {
        await withPage(browser, { viewport: { width: 1400, height: 900 }, locale }, async (page) => {
          await configureSettingsPage(page, { output_directory: "{{bundleWorkspace}}/out" });
          await page.goto(`${url}/next/settings`);
          await page.locator(`html[lang="${locale === "en-US" ? "en" : locale}"]`).waitFor();
          const configPath = page
            .getByRole("main")
            .locator("code")
            .filter({ hasText: /config\.toml/ });
          await configPath.waitFor();
          assert.equal(await configPath.textContent(), config);
          await page.getByRole("main").getByText(`${workspace}/samples`, { exact: true }).waitFor();
          await page.getByRole("main").getByText("/fixture/app/out", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
          assert.doesNotMatch(await page.getByRole("main").innerText(), /\{\{/);
        });
      })
    )
  );
});

test("#2009: folder choices show saved paths and only move files after confirmation", async (t) => {
  const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);
  const engine = browser.browserType().name();

  await runConcurrent([
    // Flow A: placement notices, disk usage, reviewing & cancelling all 6 folders + cancelled picker (zero writes).
    withPage(browser, { viewport: { width: 1400, height: 900 }, locale: "en-US" }, async (page) => {
      const values = Object.fromEntries(folders.map(([key]) => [key, `{{usersWorkspace}}/${key}`]));
      await configureSettingsPage(page, values);
      let picked = `${workspace}/new`;
      const writes = [];
      await page.route("**/api/path/pick", (route) =>
        route.fulfill({ json: picked ? { path: picked, cancelled: false } : { cancelled: true } })
      );
      await page.route("**/api/next/settings/storage", (route) => {
        const { usage, candidate } = route.request().postDataJSON();
        return route.fulfill({
          json: usage
            ? { bytes: Object.fromEntries(folders.map(([key]) => [key, 2e9])) }
            : candidate
              ? { placement: { candidate: "cloud" } }
              : { placement: { reference_library: "cloud", temp_directory: "network" } },
        });
      });
      await page.route("**/api/next/settings/save", (route) => {
        const { values: patch } = route.request().postDataJSON();
        writes.push(patch);
        return route.fulfill({ json: { values } });
      });
      await page.route("**/api/workspace-location/move", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({
          contentType: "application/x-ndjson",
          body: `${JSON.stringify({ type: "complete" })}\n`,
        });
      });
      await page.goto(`${url}/next/settings`);
      const folderGroup = page.getByRole("region", { name: "Folders" });
      const row = (title) => folderGroup.getByRole("group", { name: title, exact: true });
      const choose = (title) => row(title).getByRole("button", { name: "Choose folder…" });
      await row("Outputs").waitFor();
      await row("Temporary work").waitFor();
      assert.equal(await row("Reference Data library").isVisible(), false);
      await folderGroup.getByText("Library and log folders", { exact: true }).click();
      await row("Reference Data library")
        .getByText(/cloud-synced/)
        .waitFor();
      await row("Temporary work")
        .getByText(/network filesystem/)
        .waitFor();
      await page.getByRole("button", { name: "Check disk use" }).click();
      for (const [key, title] of folders) {
        await row(title).getByText(`${workspace}/${key}`, { exact: true }).waitFor();
        await row(title).getByText("2 GB used").waitFor();
        await choose(title).click();
        const review = row(title).getByRole("group", { name: `Change ${title}?` });
        await review.getByText(picked, { exact: true }).waitFor();
        assert.doesNotMatch(await review.innerText(), /\{\{/);
        await review.getByText(/files here may be uploaded/i).waitFor();
        await review.getByRole("button", { name: "Move contents" }).waitFor();
        await review.getByRole("button", { name: "Cancel" }).click();
        await review.waitFor({ state: "hidden" });
      }
      assert.deepEqual(writes, []);
      picked = null;
      const cancelled = page.waitForResponse((response) => response.url().endsWith("/api/path/pick"));
      void cancelled.catch(() => undefined);
      await choose("Outputs").click();
      await cancelled;
      assert.deepEqual(writes, []);
    }),
    // Flow B: Change setting only, refused move, confirmed move + reload, mobile layout & screenshot.
    withPage(browser, { viewport: { width: 1400, height: 900 }, locale: "en-US" }, async (page) => {
      const values = Object.fromEntries(folders.map(([key]) => [key, `{{usersWorkspace}}/${key}`]));
      await configureSettingsPage(page, values);
      const picked = "/fixture/new";
      const writes = [];
      let refused = true;
      await page.route("**/api/path/pick", (route) => route.fulfill({ json: { path: picked, cancelled: false } }));
      await page.route("**/api/next/settings/storage", (route) => {
        const { candidate } = route.request().postDataJSON();
        return route.fulfill({
          json: candidate
            ? { placement: { candidate: "cloud" } }
            : { placement: { reference_library: "cloud", temp_directory: "network" } },
        });
      });
      await page.route("**/api/next/settings/save", (route) => {
        const { values: patch, expected } = route.request().postDataJSON();
        assert.deepEqual(expected, { reference_library: "{{usersWorkspace}}/reference_library" });
        writes.push(patch);
        Object.assign(values, patch);
        return route.fulfill({ json: { values } });
      });
      await page.route("**/api/workspace-location/move", (route) => {
        const { folder, key, expected } = route.request().postDataJSON();
        assert.equal(expected.value, "{{usersWorkspace}}/mygenomes_library");
        writes.push({ moved: key, folder });
        const event = refused
          ? { type: "error", error: "Moving needs 2 GB, but only 1 GB is free." }
          : { type: "complete" };
        if (!refused) values[key] = folder;
        return route.fulfill({ contentType: "application/x-ndjson", body: `${JSON.stringify(event)}\n` });
      });
      await page.goto(`${url}/next/settings`);
      const folderGroup = page.getByRole("region", { name: "Folders" });
      const row = (title) => folderGroup.getByRole("group", { name: title, exact: true });
      const choose = (title) => row(title).getByRole("button", { name: "Choose folder…" });
      await row("Outputs").waitFor();
      await folderGroup.getByText("Library and log folders", { exact: true }).click();
      await choose("Reference Data library").click();
      const referenceReview = row("Reference Data library").getByRole("group", {
        name: "Change Reference Data library?",
      });
      await referenceReview.getByRole("button", { name: "Change setting only" }).click();
      await referenceReview.waitFor({ state: "hidden" });
      await row("Reference Data library").getByText("/fixture/new", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
      assert.deepEqual(writes, [{ reference_library: "/fixture/new" }]);
      await choose("My Genomes library").click();
      const libraryReview = row("My Genomes library").getByRole("group", { name: "Change My Genomes library?" });
      await libraryReview.getByRole("button", { name: "Move contents" }).click();
      await row("My Genomes library")
        .getByRole("alert")
        .filter({ hasText: /needs 2 GB/ })
        .waitFor();
      assert.equal(values.mygenomes_library, "{{usersWorkspace}}/mygenomes_library");
      refused = false;
      const reloaded = page.waitForEvent("domcontentloaded");
      void reloaded.catch(() => undefined);
      await libraryReview.getByRole("button", { name: "Move contents" }).click();
      await reloaded;
      await folderGroup.getByText("Library and log folders", { exact: true }).click();
      await row("My Genomes library").getByText("/fixture/new", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
      await page.setViewportSize({ width: 420, height: 800 });
      await assertMainFits(page);
      await mkdir(shots, { recursive: true });
      await page.getByRole("region", { name: "Folders" }).screenshot({ path: `${shots}/folders-${engine}.png` });
    }),
  ]);
});

test("#2009: a redacted draft stays offline until explicitly sent to GitHub", async (t) => {
  const { page, url, engine } = await settingsPage(t, {});
  await page.addInitScript(() => {
    Object.defineProperty(globalThis.navigator, "clipboard", {
      value: {
        writeText: async (text) => {
          globalThis.copied = text;
        },
      },
    });
  });
  const drafts = [];
  const outside = [];
  const opened = [];
  await page.route(
    (target) => target.origin !== url,
    (route) => {
      outside.push(route.request().url());
      return route.abort();
    }
  );
  await page.route("**/api/next/settings/storage", (route) => route.fulfill({ json: { placement: {} } }));
  await page.route("**/api/next/problem-report/preview", (route) => {
    const options = route.request().postDataJSON();
    drafts.push(options);
    return route.fulfill({
      json: {
        id: `draft-${drafts.length}`,
        title: options.title,
        description: "[redacted]",
        diagnostics: "## Diagnostics\n\nsamtools: 1.21",
        shortened: true,
      },
    });
  });
  await page.route("**/api/next/problem-report/open", (route) => {
    opened.push(route.request().postDataJSON());
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto(`${url}/next/settings`);
  const diagnostics = page.getByRole("region", { name: "Diagnostics" });
  const report = diagnostics.getByText("Problem report", { exact: true });
  await report.waitFor();
  assert.equal(await diagnostics.getByLabel("Include diagnostics from").isVisible(), false);
  await report.click();
  await page.getByLabel("Include diagnostics from").selectOption({ label: "Last failed run" });
  await page.getByText("Report options", { exact: true }).click();
  await page.getByLabel("Issue title (optional)").fill("Synthetic report");
  await page.getByLabel("What happened? (optional)").fill("A private detail");
  await page.getByLabel("Log lines to include").fill("12");
  await page.getByLabel("Maximum link length").fill("4200");
  const launch = page.getByRole("button", { name: "Open a prefilled GitHub issue" });
  assert.equal(await launch.count(), 0);
  await page.getByRole("button", { name: "Preview report" }).click();
  const preview = page.getByLabel("Redacted report preview");
  await preview.waitFor();
  assert.match(await preview.inputValue(), /Synthetic report\n\n\[redacted\][\s\S]*samtools: 1.21/);
  assert.deepEqual(drafts, [
    {
      title: "Synthetic report",
      description: "A private detail",
      lastFailed: true,
      "log-lines": 12,
      "max-url-length": 4200,
    },
  ]);
  await page.getByRole("button", { name: "Copy report" }).click();
  await page.getByRole("status").filter({ hasText: "Report copied." }).waitFor();
  assert.equal(await page.evaluate(() => globalThis.copied), await preview.inputValue());
  await launch.click();
  const consent = page.getByRole("group", { name: "Send this draft to GitHub?" });
  await consent.getByText(/Nothing is submitted automatically/).waitFor();
  await consent.getByRole("button", { name: "Cancel" }).click();
  await consent.waitFor({ state: "hidden" });
  assert.deepEqual(opened, []);
  await launch.click();
  await mkdir(shots, { recursive: true });
  await page.getByRole("region", { name: "Diagnostics" }).screenshot({ path: `${shots}/report-${engine}.png` });
  await consent.getByRole("button", { name: "Open draft on GitHub" }).click();
  await page.getByRole("status").filter({ hasText: "The draft opened" }).waitFor();
  assert.deepEqual(opened, [{ id: "draft-1", confirmed: true }]);
  assert.deepEqual(outside, []);
  await diagnostics.getByRole("button", { name: "Close preview" }).click();
  await preview.waitFor({ state: "hidden" });
  assert.equal(await page.evaluate(() => document.activeElement?.textContent?.trim()), "Preview report");
});
