import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
import { withPausedPollClock } from "./poll-clock.mjs";

const workspace = "/fixture/workspace";
const config = `${workspace}/config.toml`;

function settingsPayload(overrides = {}) {
  return {
    workspace,
    bundleWorkspace: "/fixture/app",
    path: config,
    target: config,
    workspaceRevision: "rev-2197",
    allowedRoots: [],
    allowedRootLabels: [],
    rootsRestartRequired: false,
    values: { keep_awake: false },
    ui: "next",
    remote: false,
    network: { mode: "off", consent: "accepted", allowUpdateChecks: false },
    ...overrides,
  };
}

async function advancePoll(page, getCount, matchResponse, expectedIntervalMs) {
  const before = getCount();
  const maxBudgetMs = expectedIntervalMs + Math.min(1_000, expectedIntervalMs);
  const tickMs = Math.min(500, Math.max(100, Math.floor(expectedIntervalMs / 2)));
  const response = page.waitForResponse(matchResponse, { timeout: 5_000 });
  void response.catch(() => undefined);
  return withPausedPollClock(page, maxBudgetMs, async (advanced) => {
    while (getCount() === before && advanced < maxBudgetMs) {
      await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
      if (getCount() > before) break;
      const step = Math.min(tickMs, maxBudgetMs - advanced);
      await page.clock.fastForward(step);
      advanced += step;
    }
    // Fake time drives the timer, not real request/response delivery.
    const settled = await response;
    assert.ok(getCount() > before, `Expected poll within ${maxBudgetMs}ms of fake time`);
    await settled.finished();
    return settled;
  });
}

async function desktopPage(t, settings, { installClock = false } = {}) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  if (installClock) await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route("**/api/manifest*", (route) => route.fulfill({ json: { localizationCode: "en" } }));
  await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/api/next/settings", (route) => route.fulfill({ json: settings() }));
  return { page, url };
}

test(
  "#2603: browser Allow another folder requires explicit path entry and confirmation",
  { timeout: 45_000 },
  async (t) => {
    const newFolder = "/fixture/new-genomes";
    const alias = "/fixture/alias";
    let roots = [];
    const rootCalls = [];
    const { page, url } = await desktopPage(t, () =>
      settingsPayload({ allowedRoots: roots, allowedRootLabels: roots })
    );
    await page.route("**/v1/library*", (route) =>
      route.fulfill({ json: { people: [], unassigned: [], unlisted: [], version: "v1", truncated: false } })
    );
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/v1/browse*", (route) => {
      const query = new URL(route.request().url()).searchParams;
      if (query.get("root") === "new-root") {
        return route.fulfill({
          json: {
            entries: [{ root: "new-root", path: "sample.bam", name: "sample.bam", kind: "BAM", file_version: "f1" }],
            truncated: false,
          },
        });
      }
      return route.fulfill({
        json: {
          entries: roots.includes(newFolder)
            ? [{ root: "new-root", path: "", name: "new-genomes", kind: "directory" }]
            : [],
          truncated: false,
        },
      });
    });
    await page.route("**/api/path/pick", (route) => {
      const { kind, newRoot, selection } = route.request().postDataJSON();
      assert.equal(kind, "directory");
      assert.equal(newRoot, true);
      if (selection === undefined) return route.fulfill({ json: { picker: "manual" } });
      assert.equal(selection, alias);
      return route.fulfill({ json: { cancelled: false, path: alias, canonicalPath: newFolder } });
    });
    await page.route("**/api/next/settings/allowed-roots", (route) => {
      const body = route.request().postDataJSON();
      assert.equal(route.request().headers()["x-wgse-workspace-revision"], "rev-2197");
      rootCalls.push(body);
      roots = [body.confirmedCanonicalPath];
      return route.fulfill({
        json: { allowedRoots: roots, allowedRootLabels: roots, rootsRestartRequired: false },
      });
    });

    await page.goto(`${url}/next/add`);
    await page.getByRole("button", { name: "Choose files" }).click();
    await page.getByRole("button", { name: "Allow another folder…" }).click();
    const manual = page.getByRole("dialog").filter({ has: page.getByRole("textbox", { name: "Absolute path" }) });
    await manual.getByRole("textbox", { name: "Absolute path" }).fill(alias);
    await manual.getByRole("button", { name: "Use selection" }).click();
    const confirm = page.getByRole("group", { name: "Allow access to this folder?" });
    await confirm.getByText(newFolder, { exact: true }).waitFor();
    assert.equal(await confirm.getByText(alias, { exact: true }).count(), 0);
    assert.equal(rootCalls.length, 0);
    await confirm.getByRole("button", { name: "Allow folder", exact: true }).click();
    await page.getByRole("button", { name: "new-genomes", exact: true }).click(); // locator-guard: dynamic — fixture directory name
    await page.getByRole("button", { name: /sample\.bam/ }).waitFor();
    assert.deepEqual(rootCalls, [
      { action: "add", folder: alias, confirmedCanonicalPath: newFolder, path: config, target: config, expected: [] },
    ]);
  }
);

test(
  "#2197: AddFilePicker defers while a job runs, enables inline Apply now once idle, and surfaces restart errors",
  { timeout: 45_000 },
  async (t) => {
    const newFolder = "/fixture/busy-genomes";
    let browseCount = 0;
    let jobsPolls = 0;
    let activeJob = true;
    let applied = false;
    let failRestart = false;
    const applyCalls = [];
    const { page, url } = await desktopPage(t, () => settingsPayload(), { installClock: true });
    await page.route("**/api/next/jobs*", (route) => {
      const pathname = new URL(route.request().url()).pathname;
      if (pathname.endsWith("/events")) {
        return route.fulfill({ status: 503, json: { error: { code: "busy", message: "busy" } } });
      }
      if (pathname === "/api/next/jobs") jobsPolls += 1;
      return route.fulfill({
        json: {
          jobs: [
            {
              id: "job-busy-1",
              op: "analyze/coverage",
              status: activeJob ? "running" : "succeeded",
              created: "2026-01-01T00:00:00Z",
              ...(activeJob ? {} : { finished: "2026-01-01T00:01:00Z" }),
            },
          ],
        },
      });
    });
    await page.route("**/v1/library*", (route) =>
      route.fulfill({ json: { people: [], unassigned: [], unlisted: [], version: "v1", truncated: false } })
    );
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/v1/browse*", (route) => {
      browseCount += 1;
      return route.fulfill({
        json: {
          entries: applied ? [{ root: "busy-root", path: "", name: "busy-genomes", kind: "directory" }] : [],
          truncated: false,
        },
      });
    });
    await page.route("**/api/path/pick", (route) =>
      route.fulfill({ json: { cancelled: false, path: newFolder, canonicalPath: newFolder } })
    );
    await page.route("**/api/next/settings/allowed-roots", (route) => {
      const body = route.request().postDataJSON();
      applyCalls.push(body.action);
      if (failRestart) {
        return route.fulfill({
          json: {
            allowedRoots: [newFolder],
            allowedRootLabels: [newFolder],
            rootsRestartRequired: true,
            rootsRestartFailed: true,
          },
        });
      }
      if (activeJob) {
        return route.fulfill({
          json: { allowedRoots: [newFolder], allowedRootLabels: [newFolder], rootsRestartRequired: true },
        });
      }
      applied = true;
      return route.fulfill({
        json: { allowedRoots: [newFolder], allowedRootLabels: [newFolder], rootsRestartRequired: false },
      });
    });

    await page.goto(`${url}/next/add`);
    await page.getByRole("button", { name: "Choose files" }).click();
    await page.getByRole("button", { name: "Allow another folder…" }).click();
    await page.getByRole("button", { name: "Allow folder", exact: true }).click();
    await page
      .getByRole("status")
      .filter({ hasText: "Folder saved. Once running jobs finish, choose Apply now here or in Settings" })
      .waitFor();
    const apply = page.getByRole("button", { name: "Apply now", exact: true });
    await apply.waitFor();
    assert.equal(await apply.isDisabled(), true, "inline Apply now stays disabled while a job is running");
    assert.equal(browseCount, 1);

    // Once the job finishes and the jobs poll observes idle, inline Apply now becomes enabled.
    activeJob = false;
    failRestart = true;
    await advancePoll(
      page,
      () => jobsPolls,
      (response) => new URL(response.url()).pathname === "/api/next/jobs" && response.request().method() === "GET",
      5_000
    );
    await page.getByRole("button", { name: "Apply now", exact: true, disabled: false }).waitFor({ timeout: 10_000 });

    // A failed server restart surfaces an explicit alert and does not refresh the picker.
    await apply.click();
    await page.getByRole("alert").filter({ hasText: "WGS Extract couldn’t reload them" }).waitFor();
    assert.equal(browseCount, 1);

    // Retrying inline Apply now once the server can restart applies and refreshes the picker listing.
    failRestart = false;
    await apply.click();
    await page.getByRole("button", { name: "busy-genomes", exact: true }).waitFor(); // locator-guard: dynamic — fixture directory name
    assert.equal(browseCount, 2);
    assert.deepEqual(applyCalls, ["add", "apply", "apply"]);
  }
);

test("#2197: PathPicker allows a new folder inline without leaving the tool form", { timeout: 45_000 }, async (t) => {
  const extraFolder = "/fixture/extra-samples";
  let roots = ["/fixture/existing"];
  let pickCancelled = true;
  const { page, url } = await desktopPage(t, () => settingsPayload({ allowedRoots: roots, allowedRootLabels: roots }));
  await page.route("**/v1/library*", (route) =>
    route.fulfill({ json: { people: [], unassigned: [], unlisted: [], version: "v1", truncated: false } })
  );
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  await page.route("**/v1/system", (route) =>
    route.fulfill({ json: { architecture: null, logical_cpus: null, memory_bytes: null, gpu: null } })
  );
  await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [{ op: "workflow/batch", kind: "job" }] } }));
  await page.route("**/v1/ops/workflow/batch", (route) =>
    route.fulfill({
      json: {
        kind: "job",
        summary: "Fixture operation",
        certification: "Tested",
        command: "fixture",
        op: "workflow/batch",
        params: {
          properties: {
            directory: {
              type: "string",
              format: "path",
              "x-ui-label": "Sample folder",
              "x-ui-path-kind": "directory",
            },
          },
          required: ["directory"],
        },
      },
    })
  );
  await page.route("**/v1/browse?*", (route) => {
    const root = new URL(route.request().url()).searchParams.get("root");
    if (root === "extra") {
      return route.fulfill({ json: { folder: extraFolder, entries: [], truncated: false } });
    }
    const entries = [
      { root: "existing", path: "", name: "existing", kind: "directory", absolute: "/fixture/existing" },
      ...(roots.includes(extraFolder)
        ? [{ root: "extra", path: "", name: "extra-samples", kind: "directory", absolute: extraFolder }]
        : []),
    ];
    return route.fulfill({ json: { entries, truncated: false } });
  });
  await page.route("**/api/path/pick", (route) =>
    route.fulfill({
      json: pickCancelled ? { cancelled: true } : { cancelled: false, path: extraFolder, canonicalPath: extraFolder },
    })
  );
  await page.route("**/api/next/settings/allowed-roots", (route) => {
    const body = route.request().postDataJSON();
    roots = [...roots, body.folder];
    return route.fulfill({
      json: { allowedRoots: roots, allowedRootLabels: roots, rootsRestartRequired: false },
    });
  });

  await page.goto(`${url}/next/task/several-people?tool=batch-file`);
  await page.getByRole("button", { name: "Browse for Sample folder", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "existing", exact: true }).waitFor(); // locator-guard: dynamic — fixture directory name

  // Cancelled native picker leaves no alert or confirmation.
  const cancelledPick = page.waitForResponse((response) => response.url().endsWith("/api/path/pick"));
  await dialog.getByRole("button", { name: "Allow another folder…" }).click();
  await cancelledPick;
  assert.equal(await dialog.getByRole("alert").count(), 0);
  assert.equal(await dialog.getByRole("group", { name: "Allow access to this folder?" }).count(), 0);

  // Confirming a picked folder reloads the picker immediately so it can be selected in place.
  pickCancelled = false;
  await dialog.getByRole("button", { name: "Allow another folder…" }).click();
  const confirm = dialog.getByRole("group", { name: "Allow access to this folder?" });
  await confirm.getByText(extraFolder, { exact: true }).waitFor();
  await confirm.getByRole("button", { name: "Allow folder", exact: true }).click();
  await dialog.getByRole("button", { name: "extra-samples", exact: true }).click(); // locator-guard: dynamic — fixture directory name
  await dialog.getByRole("button", { name: "Use this folder", exact: true }).click();
  assert.equal(await page.getByRole("textbox", { name: "Sample folder", exact: true }).inputValue(), extraFolder);
});

test(
  "#2197: Settings AllowedRoots updates live when idle and offers Apply now when deferred",
  { timeout: 45_000 },
  async (t) => {
    const firstFolder = "/fixture/live-folder";
    const secondFolder = "/fixture/deferred-folder";
    let roots = [];
    let jobRunning = false;
    let failRestart = false;
    let picked = firstFolder;
    const { page, url } = await desktopPage(t, () =>
      settingsPayload({ allowedRoots: roots, allowedRootLabels: roots })
    );
    await page.route("**/api/path/pick", (route) =>
      route.fulfill({ json: { cancelled: false, path: picked, canonicalPath: picked } })
    );
    await page.route("**/api/next/settings/allowed-roots", (route) => {
      const body = route.request().postDataJSON();
      if (body.action === "add") roots = [...roots, body.folder];
      return route.fulfill({
        json: {
          allowedRoots: roots,
          allowedRootLabels: roots,
          rootsRestartRequired: jobRunning || failRestart,
          ...(failRestart ? { rootsRestartFailed: true } : {}),
        },
      });
    });

    await page.goto(`${url}/next/settings`);
    await page.getByRole("button", { name: "Add a folder…" }).click();
    await page.getByRole("button", { name: "Allow folder", exact: true }).click();
    await page.getByRole("status").filter({ hasText: "Folder permissions updated." }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Apply now" }).count(), 0);

    // Now simulate an active job: adding defers and offers Apply now.
    jobRunning = true;
    picked = secondFolder;
    await page.getByRole("button", { name: "Add a folder…" }).click();
    await page.getByRole("button", { name: "Allow folder", exact: true }).click();
    await page
      .getByRole("status")
      .filter({ hasText: "Folder changes are saved. Once running jobs finish, choose Apply now" })
      .waitFor();
    const apply = page.getByRole("button", { name: "Apply now", exact: true });
    await apply.click();
    await page.getByRole("status").filter({ hasText: "A job is still running." }).waitFor();

    // If restarting the replacement server fails, surface an explicit error and keep Apply now available.
    jobRunning = false;
    failRestart = true;
    await apply.click();
    await page.getByRole("alert").filter({ hasText: "WGS Extract couldn’t reload them" }).waitFor();
    assert.equal(await page.getByRole("status").filter({ hasText: "Folder permissions updated." }).count(), 0);

    // Once idle and restart succeeds, Apply now clears the deferred prompt.
    failRestart = false;
    await apply.click();
    await page.getByRole("status").filter({ hasText: "Folder permissions updated." }).waitFor();
    assert.equal(await apply.count(), 0);
  }
);

test("#2197: remote sessions do not expose folder-permission controls", { timeout: 45_000 }, async (t) => {
  const { page, url } = await desktopPage(t, () =>
    settingsPayload({
      remote: true,
      allowedRoots: ["/fixture/existing"],
      allowedRootLabels: ["/fixture/existing"],
      rootsRestartRequired: true,
    })
  );
  await page.goto(`${url}/next/settings`);
  await page.getByText("/fixture/existing", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
  assert.equal(await page.getByRole("button", { name: "Add a folder…" }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "Remove" }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "Apply now" }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "Allow another folder…" }).count(), 0);
});
