import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function openBrowser(t, deviceScaleFactor = 1) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor,
    colorScheme: "light",
    locale: "en-US",
  });
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-token";
    Object.defineProperty(globalThis.navigator, "clipboard", {
      value: {
        async writeText(value) {
          globalThis.sessionStorage.setItem("clipboard", value);
        },
      },
    });
  });
  return { page, url };
}

test(
  "Job action errors surface specific server messages, View log links, and dismiss cleanly without locking buttons",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    const jobs = [
      {
        id: "running-1",
        op: "reads/sort",
        status: "running",
        created: "2026-12-15T02:00:00Z",
        output_count: 0,
      },
      {
        id: "failed-1",
        op: "reads/index",
        status: "failed",
        created: "2026-12-15T01:00:00Z",
        finished: "2026-12-15T01:01:00Z",
        output_count: 0,
        error: { code: "usage", message: "Missing required parameter(s): input." },
      },
      {
        id: "done-1",
        op: "qc/coverage",
        status: "succeeded",
        created: "2026-12-15T00:00:00Z",
        finished: "2026-12-15T00:05:00Z",
        output_count: 1,
      },
    ];
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
    );
    await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) => route.fulfill({ json: { jobs } }));
    await page.route("**/api/next/jobs/running-1/events", (route) => route.fulfill({ status: 503 }));
    await page.route("**/v1/jobs/failed-1/rerun", (route) =>
      route.fulfill({
        status: 400,
        json: { error: { code: "usage", message: "Missing required parameter(s): input." } },
      })
    );
    await page.route("**/api/next/jobs/running-1", (route) => {
      if (route.request().method() === "DELETE") {
        // Real DELETE /api/next/jobs/:id envelope uses flat { error, code }.
        return route.fulfill({
          status: 409,
          json: { error: "Job already stopped before cancel arrived.", code: "already_stopped" },
        });
      }
      return route.fulfill({ json: jobs[0] });
    });
    await page.route("**/api/next/jobs/running-1?connect=1", (route) => route.fulfill({ json: jobs[0] }));
    await page.route("**/api/next/jobs/running-1/log", (route) =>
      route.fulfill({ body: "Job: running-1\nSorting alignment chunks...\n" })
    );
    let historyAttempt = 0;
    await page.route("**/v1/job-history/done-1", (route) => {
      historyAttempt++;
      if (historyAttempt === 1) {
        return route.fulfill({ status: 401, json: { error: { code: "unauthorized" } } });
      }
      return route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } });
    });
    await page.route("**/api/state/save", (route) =>
      route.fulfill({
        status: 500,
        json: { error: { code: "state_save_failed", message: "Could not write desktop state file." } },
      })
    );

    await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
    const attention = page.getByRole("region", { name: "Needs you" });
    const rerunButton = attention.getByRole("button", { name: "Run again", exact: true });
    await rerunButton.click();

    // 1. 400 validation error surfaces real server message + technical details + View log + Dismiss.
    const alert = page.getByRole("alert");
    await alert.getByText("Missing required parameter(s): input.").waitFor(); // locator-guard: dynamic — mocked server validation message
    assert.equal(
      await alert.getByRole("link", { name: "View log", exact: true }).getAttribute("href"),
      "/next/jobs/failed-1#log"
    );
    await alert.getByText("Technical details", { exact: true }).click();
    await alert.getByText("HTTP 400 · usage").waitFor(); // locator-guard: dynamic — composed HTTP status and error code
    await alert.getByRole("button", { name: "Dismiss", exact: true }).click();
    assert.equal(await alert.count(), 0);
    assert.equal(await rerunButton.isDisabled(), false);

    // 2. 409 cancel conflict (flat {error, code}) surfaces specific conflict reason + clickable View log link.
    const runningSection = page.getByRole("region", { name: "Running" });
    await runningSection.getByRole("button", { name: "Stop job…", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Stop job", exact: true }).click();
    await alert.getByText("Job already stopped before cancel arrived.").waitFor(); // locator-guard: dynamic — mocked conflict message
    const runningLogLink = alert.getByRole("link", { name: "View log", exact: true });
    assert.equal(await runningLogLink.getAttribute("href"), "/next/jobs/running-1#log");
    await runningLogLink.click();
    await page.waitForURL(/\/next\/jobs\/running-1#log$/);
    await page
      .getByRole("region", { name: "Job output" })
      .getByText(/Sorting alignment chunks/)
      .waitFor(); // locator-guard: dynamic — mocked log line
    await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });

    // 3. Failed dismiss shows clear feedback and keeps card controls enabled.
    const dismissAttentionBtn = attention.getByRole("button", { name: "Dismiss from Needs you", exact: true });
    await dismissAttentionBtn.click();
    await alert.getByText("Couldn’t save the dismissal.").waitFor();
    await alert.getByRole("button", { name: "Dismiss", exact: true }).click();
    assert.equal(await dismissAttentionBtn.isDisabled(), false);

    // 4. 401 history removal shows session refreshed + Reload page button and keeps buttons unlocked.
    const historySection = page.getByRole("region", { name: "History" });
    const removeBtn = historySection.getByRole("button", { name: /Remove .* from history/ });
    await removeBtn.click();
    await page.getByRole("dialog").getByRole("button", { name: "Remove from history", exact: true }).click();
    await alert.getByText("Your session refreshed — reload the page to reconnect.").waitFor();
    await alert.getByRole("button", { name: "Reload page", exact: true }).waitFor();
    assert.equal(await removeBtn.isDisabled(), false);

    // 5. 404 history removal shows missing-job message without a broken View log link.
    await removeBtn.click();
    await page.getByRole("dialog").getByRole("button", { name: "Remove from history", exact: true }).click();
    await alert.getByText("This job is no longer in history — the list has been refreshed.").waitFor();
    assert.equal(await alert.getByRole("link", { name: "View log", exact: true }).count(), 0);
  }
);

for (const deviceScaleFactor of [1, 2]) {
  for (const status of ["failed", "interrupted"]) {
    test(
      `JobCard uses one keyboard log disclosure and Copy error & log (${status}, scale ${deviceScaleFactor})`,
      { timeout: 45_000 },
      async (t) => {
        const { page, url } = await openBrowser(t, deviceScaleFactor);
        const command = "wgsextract reads index --input /allowed/sample.bam";
        const failedJob = {
          id: "card-fail",
          op: "reads/index",
          status,
          created: "2026-12-15T01:00:00Z",
          finished: "2026-12-15T01:01:00Z",
          output_count: 0,
          invocation: { shell: "posix", command, argv: ["wgsextract", "reads", "index"] },
          error: { code: "usage", message: "Missing required parameter(s): input." },
        };
        await page.route("**/api/next/settings", (route) =>
          route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
        );
        await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
        await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) =>
          route.fulfill({ json: { jobs: [failedJob] } })
        );
        await page.route("**/api/next/jobs/card-fail?connect=1", (route) => route.fulfill({ json: failedJob }));
        await page.route("**/api/next/jobs/card-fail/log", (route) =>
          route.fulfill({
            body: "Traceback (most recent call last):\nRequestError: Missing required parameter(s): input.\n",
          })
        );

        await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
        const card = page.getByRole("region", { name: "Needs you" }).getByRole("article");
        assert.equal(await card.getByRole("region", { name: "Job output" }).count(), 0);

        // #2907 D1: the native disclosure replaces both duplicate toggle buttons.
        const log = card.locator("details.job-log");
        const summary = log.locator("summary");
        await summary.waitFor();
        assert.equal(await summary.count(), 1);
        assert.equal(await summary.innerText(), "Log");
        assert.equal(await card.getByRole("button", { name: /^(View|Hide) log$/ }).count(), 0);
        // #2907 D1: opening the log must reveal it inside a short scroll container.
        await card.evaluate((element) => {
          element.style.height = "320px";
          element.style.overflowY = "auto";
        });
        await log.evaluate((element) => {
          element.parentElement.style.marginTop = "400px";
          element.style.height = "180px";
          element.style.overflowY = "auto";
          // Chromium rounds scrollTop to CSS pixels. Align the synthetic log offset
          // within the card so full containment is attainable with any font metrics.
          const card = element.closest("article");
          const offset = element.getBoundingClientRect().top - card.getBoundingClientRect().top;
          element.parentElement.style.marginTop = `${400 + Math.ceil(offset) - offset}px`;
        });
        await summary.evaluate((element) => {
          element.focus({ preventScroll: true });
          const card = element.closest("article");
          card.scrollTop += element.getBoundingClientRect().top - card.getBoundingClientRect().top - 250;
        });
        const scrollBeforeOpen = await card.evaluate((element) => element.scrollTop);
        await page.keyboard.press("Enter");
        await card.locator("details.job-log[open]").waitFor();
        await card
          .getByRole("region", { name: "Job output" })
          .getByText(/RequestError: Missing required parameter/)
          .waitFor(); // locator-guard: dynamic — mocked log line
        assert.equal(await card.getByLabel("Recorded command").textContent(), command);
        await page.waitForFunction(
          ({ element, before }) => {
            const card = element.closest("article");
            const bounds = card.getBoundingClientRect();
            const logBounds = element.getBoundingClientRect();
            return card.scrollTop > before && logBounds.top >= bounds.top && logBounds.bottom <= bounds.bottom;
          },
          { element: await log.elementHandle(), before: scrollBeforeOpen }
        );

        await card.getByRole("button", { name: "Copy error & log", exact: true }).click();
        await card.getByText("Error and log copied.").waitFor();
        const copied = await page.evaluate(() => globalThis.sessionStorage.getItem("clipboard"));
        assert.match(copied, /^Error: Missing required parameter\(s\): input\. \(usage\)/);
        assert.match(copied, /Command: wgsextract reads index --input \/allowed\/sample\.bam/);
        assert.match(copied, /Log:\nTraceback \(most recent call last\):/);
        await summary.focus();
        await page.keyboard.press("Space");
        await card.locator("details.job-log:not([open])").waitFor();
        assert.equal(await summary.evaluate((element) => element === globalThis.document.activeElement), true);
        assert.equal(await card.getByRole("region", { name: "Job output" }).count(), 0);
      }
    );
  }
}

test(
  "JobResult auto-opens logs on failed jobs, shows helpful log load errors, and surfaces rerun errors",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    const command = "wgsextract reads sort --input /allowed/sample.bam";
    const jobs = {
      "fail-with-log": {
        id: "fail-with-log",
        op: "reads/sort",
        status: "failed",
        kind: "job",
        output_count: 1,
        created: "2026-12-15T01:00:00Z",
        finished: "2026-12-15T01:01:00Z",
        invocation: { shell: "posix", command, argv: ["wgsextract", "reads", "sort"] },
        error: {
          code: "failure",
          message:
            "The worker exited (1) without a result; its log has details. Last log line: ImportError: libhts.so.3",
        },
        result: {
          outputs: [{ path: "/allowed/partial.bam" }],
        },
      },
      "fail-missing-log": {
        id: "fail-missing-log",
        op: "reads/sort",
        status: "failed",
        kind: "job",
        created: "2026-12-15T01:00:00Z",
        error: { code: "failure", message: "Crash" },
      },
      "fail-unauth-log": {
        id: "fail-unauth-log",
        op: "reads/sort",
        status: "interrupted",
        kind: "job",
        created: "2026-12-15T01:00:00Z",
        error: { code: "failure", message: "Interrupted" },
      },
    };
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
    );
    await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) =>
      route.fulfill({ json: { jobs: Object.values(jobs), complete: true } })
    );
    for (const [id, job] of Object.entries(jobs)) {
      await page.route(`**/api/next/jobs/${id}?connect=1`, (route) => route.fulfill({ json: job }));
    }
    await page.route("**/api/next/jobs/fail-with-log/log", (route) =>
      route.fulfill({ body: "Job: fail-with-log\nImportError: libhts.so.3\n" })
    );
    await page.route("**/api/next/jobs/fail-missing-log/log", (route) =>
      route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
    );
    await page.route("**/api/next/jobs/fail-unauth-log/log", (route) =>
      route.fulfill({ status: 401, json: { error: { code: "unauthorized" } } })
    );
    let rerunCalls = 0;
    await page.route("**/v1/jobs/fail-with-log/rerun", (route) => {
      rerunCalls++;
      if (rerunCalls === 1) {
        return route.fulfill({
          status: 422,
          json: { error: { code: "invalid_params", message: "Reference FASTA is required for CRAM." } },
        });
      }
      return route.fulfill({
        status: 500,
        json: { error: { code: "worker_spawn_failed", message: "Daemon lost connection while queueing rerun." } },
      });
    });
    await page.route("**/api/next/jobs/fail-with-log/outputs", (route) =>
      route.fulfill({
        status: 500,
        json: { error: { code: "outputs_failed", message: "Storage volume is temporarily busy." } },
      })
    );

    // 1. Failed job auto-opens log and exposes Copy error & log without extra click.
    await page.goto(`${url}/next/jobs/fail-with-log`, { waitUntil: "domcontentloaded" });
    const output = page.getByRole("region", { name: "Job output" });
    await output.getByText(/ImportError: libhts\.so\.3/).waitFor(); // locator-guard: dynamic — mocked log line
    assert.equal(await page.getByLabel("Recorded command").count(), 1);
    assert.equal(await page.getByLabel("Recorded command").textContent(), command);
    await page.getByRole("button", { name: "Copy error & log", exact: true }).click();
    await page.getByText("Error and log copied.").waitFor();
    const copied = await page.evaluate(() => globalThis.sessionStorage.getItem("clipboard"));
    assert.match(copied, /Error: The worker exited \(1\)/);
    assert.match(copied, /Command: wgsextract reads sort --input \/allowed\/sample\.bam/);
    assert.match(copied, /ImportError: libhts\.so\.3/);

    // User can collapse the auto-opened log manually and it stays collapsed.
    await page.getByText("Log", { exact: true }).click();
    assert.equal(await output.count(), 0);

    // Dismissing an outputs-load error must not resurrect "Checking saved files…".
    const filesRegion = page.getByRole("region", { name: "Files made" });
    await filesRegion.getByText("Storage volume is temporarily busy.").waitFor(); // locator-guard: dynamic — mocked outputs error detail
    await filesRegion.getByRole("button", { name: "Dismiss", exact: true }).click();
    assert.equal(await filesRegion.getByText("Checking saved files…").count(), 0);

    // Rerun failure on JobResult surfaces exact server message and is dismissible.
    const runAgain = page.getByRole("button", { name: "Run again", exact: true });
    await runAgain.click();
    const alert = page.getByRole("alert");
    await alert.getByText("Reference FASTA is required for CRAM.").waitFor(); // locator-guard: dynamic — mocked validation message
    await alert.getByRole("button", { name: "Dismiss", exact: true }).click();
    assert.equal(await alert.count(), 0);

    // 500 rerun failure keeps uncertain-rerun lock AND still renders the rerun error detail.
    await runAgain.click();
    await alert.getByText("Daemon lost connection while queueing rerun.").waitFor(); // locator-guard: dynamic — mocked 500 error message
    assert.equal(await runAgain.isDisabled(), true);
    await page.getByRole("button", { name: "No new job appeared — allow retry", exact: true }).waitFor();

    // 2. 404 log load explains missing log file.
    await page.goto(`${url}/next/jobs/fail-missing-log`, { waitUntil: "domcontentloaded" });
    await page.getByText("The log file is no longer available for this job.").waitFor();

    // 3. 401 log load explains session refresh and offers Reload page.
    await page.goto(`${url}/next/jobs/fail-unauth-log`, { waitUntil: "domcontentloaded" });
    await page.getByText("Your session refreshed — reload the page to load the job log.").waitFor();
    await page.getByRole("button", { name: "Reload page", exact: true }).waitFor();
  }
);
