import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import test from "node:test";
import { launchBrowser as openBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const byronId = "1".repeat(32);
const graceId = "2".repeat(32);
// Valid 1x1 solid PNG fixture for avatar photo responses.
const sampleAvatarPng = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNg+M8AAAICAQGGK8h4AAAAAElFTkSuQmCC",
  "base64"
);

async function assertContainedAvatar(container) {
  const img = container.locator("img.avatar-img.ready").first();
  await img.waitFor();
  const src = await img.getAttribute("src");
  assert.ok(src && src.startsWith("blob:"), `expected blob URL on avatar image, got ${src}`);
  const box = await container.evaluate((el) => {
    const avatarEl = el.matches(".avatar") ? el : el.querySelector(".avatar");
    const imgEl = avatarEl?.querySelector("img.avatar-img");
    if (!avatarEl || !imgEl) return null;
    const style = globalThis.getComputedStyle(avatarEl);
    const a = avatarEl.getBoundingClientRect();
    const i = imgEl.getBoundingClientRect();
    return {
      position: style.position,
      overflow: style.overflow,
      aWidth: a.width,
      aHeight: a.height,
      iWidth: i.width,
      iHeight: i.height,
      withinX: i.left >= a.left - 1 && i.right <= a.right + 1,
      withinY: i.top >= a.top - 1 && i.bottom <= a.bottom + 1,
    };
  });
  assert.ok(box, "expected avatar container and image");
  assert.equal(box.position, "relative");
  assert.equal(box.overflow, "hidden");
  assert.ok(box.withinX && box.withinY, `avatar image escaped container: ${JSON.stringify(box)}`);
  assert.ok(box.iWidth <= box.aWidth + 1 && box.iHeight <= box.aHeight + 1, `unexpected size: ${JSON.stringify(box)}`);
}

test(
  "Next UI renders person avatars, failed-job timestamps, and log spacing consistently across Jobs, Search, Batch, Tasks, and Viewer",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const byronPng = sampleAvatarPng;
    let photo64Requests = 0;

    const byronAvatar = {
      path: "Byron.png",
      mtime: 1_760_000_000_000,
      media_type: "image/png",
      etag: "byron-avatar-v1",
      removable: true,
    };

    const jobs = [
      {
        id: "job-byron-running",
        op: "qc/coverage",
        status: "running",
        created: "2026-12-10T09:00:00Z",
        started: "2026-12-10T09:01:00Z",
        inputs: { paths: ["/genomes/byron.bam"], sample_selected: false },
        origin: { surface: "person", people: ["Byron"] },
      },
      {
        id: "job-byron-queued",
        op: "lineage/y",
        status: "queued",
        created: "2026-12-10T09:02:00Z",
        inputs: { paths: ["/genomes/byron.bam"], sample_selected: false },
        queue: { reason: "analysis_slot", position: 1 },
        origin: { surface: "person", people: ["Byron"] },
      },
      {
        id: "job-byron-failed",
        op: "ancestry/admixture",
        status: "failed",
        created: "2026-12-09T14:30:00Z",
        started: "2026-12-09T14:31:00Z",
        inputs: { paths: ["/genomes/byron.bam"], sample_selected: false },
        origin: { surface: "person", people: ["Alice"] },
        error: { code: "runtime_error", message: "Admixture exited with status 1." },
        invocation: {
          shell: "posix",
          command: "wgsextract ancestry admixture --input /genomes/byron.bam --outdir /tmp/out",
        },
      },
      {
        id: "job-byron-history-resolved",
        op: "reads/index",
        status: "failed",
        created: "2026-12-08T10:00:00Z",
        started: "2026-12-08T10:02:00Z",
        inputs: { paths: ["/genomes/byron.bam"], sample_selected: false },
        origin: { surface: "person", people: ["Byron"] },
        error: { code: "runtime_error", message: "Earlier index attempt failed." },
      },
      {
        id: "job-byron-history-lineage",
        op: "inspect",
        status: "succeeded",
        rerun_of: "job-byron-history-resolved",
        created: "2026-12-08T11:00:00Z",
        finished: "2026-12-08T11:05:00Z",
        inputs: { paths: ["/old-archive/byron.bam"], sample_selected: false },
        origin: { surface: "person", people: ["Byron"] },
      },
      {
        id: "job-unlinked-same-name",
        op: "inspect",
        status: "succeeded",
        created: "2026-12-07T08:15:00Z",
        finished: "2026-12-07T08:16:00Z",
        inputs: { paths: ["/removed-person/other.bam"], sample_selected: false },
        origin: { surface: "person", people: ["Byron"] },
      },
      {
        id: "job-grace-history",
        op: "inspect",
        status: "succeeded",
        created: "2026-12-06T12:00:00Z",
        finished: "2026-12-06T12:04:00Z",
        inputs: { paths: ["/genomes/grace.bam"], sample_selected: false },
        origin: { surface: "person", people: ["Grace Hopper"] },
      },
    ];

    const jobsById = new Map(jobs.map((job) => [job.id, job]));

    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, locale: "en-US" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });

    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
    );
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({
        json: {
          version: "a".repeat(64),
          people: [
            {
              id: byronId,
              name: "Byron",
              relationship: "Self",
              folder: "My Genomes/Byron",
              avatar: byronAvatar,
              files: [
                {
                  id: "c".repeat(64),
                  name: "byron.bam",
                  location: "/genomes/byron.bam",
                  kind: "BAM",
                  size_bytes: 2_000_000_000,
                  status: "ready",
                  build: "GRCh38",
                  readiness: { index: "present", coordinate_sorted: true },
                },
                {
                  id: "e".repeat(64),
                  name: "byron_info.txt",
                  location: "/genomes/byron_info.txt",
                  kind: "OTHER",
                  size_bytes: 4096,
                  status: "ready",
                  job: "job-byron-history-lineage",
                  source_ids: ["c".repeat(64)],
                  person_sources_complete: true,
                },
              ],
            },
            {
              id: graceId,
              name: "Grace Hopper",
              folder: "My Genomes/Grace",
              files: [
                {
                  id: "d".repeat(64),
                  name: "grace.bam",
                  location: "/genomes/grace.bam",
                  kind: "BAM",
                  size_bytes: 1_500_000_000,
                  status: "ready",
                  build: "GRCh38",
                  readiness: { index: "present", coordinate_sorted: true },
                },
              ],
            },
          ],
          unassigned: [],
          unlisted: [],
        },
      })
    );

    await page.route(`**/v1/library/people/${byronId}/photo*`, async (route) => {
      const size = new URL(route.request().url()).searchParams.get("size") ?? "64";
      if (size === "64") photo64Requests += 1;
      await route.fulfill({
        status: 200,
        headers: {
          "content-type": "image/png",
          "x-content-type-options": "nosniff",
          etag: `"${byronAvatar.etag}-t${size}"`,
        },
        body: byronPng,
      });
    });

    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs } }));
    await page.route("**/api/next/jobs/*/events", (route) => route.fulfill({ status: 503 }));
    await page.route("**/api/next/jobs/*/outputs", (route) => route.fulfill({ json: { files: [] } }));
    await page.route("**/api/next/jobs/*/log*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "text/plain; charset=utf-8",
        body: "[error] sample admixture step failed\nline 2 of log output\n",
      })
    );
    await page.route("**/v1/job-history/**", (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      if (route.request().method() === "DELETE" && id) {
        const index = jobs.findIndex((entry) => entry.id === id);
        if (index !== -1) jobs.splice(index, 1);
        jobsById.delete(id);
        return route.fulfill({ json: { removed: [id] } });
      }
      return route.fulfill({ status: 404, json: { error: "not_found" } });
    });
    await page.route(/\/api\/next\/jobs\/(?!events(?:\?|$))[^/]+$/, (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      const job = id ? jobsById.get(id) : undefined;
      return job ? route.fulfill({ json: job }) : route.fulfill({ status: 404, json: { error: "not_found" } });
    });

    await page.route("**/v1/ops/qc/coverage", (route) =>
      route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "qc/coverage",
          params: { properties: { input: { type: "string" }, outdir: { type: "string" } } },
        },
      })
    );
    await page.route("**/v1/ops/qc/coverage/estimate", (route) =>
      route.fulfill({
        json: {
          ready: true,
          diagnostics: [],
          steps: [],
          uncertainty: [],
          output_bytes: 4096,
          temp_bytes: 0,
          memory_bytes: null,
          download_bytes: null,
          wall_time_class: "under_hour",
        },
      })
    );

    // 1. /next/jobs: Running, Queued, Needs you, and History rows all show Byron's real photo avatar.
    await page.goto(`${url}/next/jobs`);
    await page.getByRole("heading", { level: 1, name: "Jobs" }).waitFor();

    const runningSection = page.locator('section[aria-label="Running"]');
    const queuedSection = page.locator('section[aria-label="Queued"]');
    const attentionSection = page.locator('section[aria-label="Needs you"]');
    const historyList = page.locator("#job-history-list");

    await assertContainedAvatar(runningSection.locator(".job-avatar").first());
    await assertContainedAvatar(queuedSection.locator(".job-avatar").first());
    await assertContainedAvatar(attentionSection.locator(".job-avatar").first());

    // Needs-you failed card without job.finished still renders a <time> timestamp.
    const attentionTime = attentionSection.locator("time").first();
    await attentionTime.waitFor();
    assert.equal(await attentionTime.getAttribute("datetime"), "2026-12-09T14:31:00Z");

    // History rows: Byron (verified lineage after path moved), Byron (resolved failure without finished),
    // unlinked name-reuse job (must NOT inherit Byron's avatar!), and Grace (initials fallback).
    const historyItems = historyList.locator("> li");
    assert.equal(await historyItems.count(), 4);
    const byronLineageRow = historyItems.nth(0);
    const byronResolvedFailureRow = historyItems.nth(1);
    const graceRow = historyItems.nth(3);
    assert.match((await byronLineageRow.textContent()) ?? "", /Byron/);
    assert.match((await byronResolvedFailureRow.textContent()) ?? "", /Byron/);
    assert.match((await graceRow.textContent()) ?? "", /Grace Hopper/);

    await assertContainedAvatar(byronLineageRow.locator(".job-avatar"));
    await assertContainedAvatar(byronResolvedFailureRow.locator(".job-avatar"));
    assert.equal(await byronResolvedFailureRow.locator("time").getAttribute("datetime"), "2026-12-08T10:02:00Z");

    // Expanding a failed history row's recovery card must NOT render a duplicate timestamp.
    await byronResolvedFailureRow.locator("details.history-recovery summary").click();
    await byronResolvedFailureRow.locator("details.history-recovery article.job-card").waitFor();
    assert.equal(
      await byronResolvedFailureRow.locator("time").count(),
      1,
      "expanded history recovery row must render exactly one <time> element"
    );

    // Removing the successful rerun moves the previously expanded failure back to "Needs you"
    // and its standalone card must keep its timestamp.
    await byronLineageRow.getByRole("button", { name: /^Remove/ }).click();
    await page
      .getByRole("dialog")
      .getByRole("button", { name: /^Remove/ })
      .click();
    await attentionSection.locator('time[datetime="2026-12-08T10:02:00Z"]').waitFor();
    assert.equal(
      await attentionSection.locator('time[datetime="2026-12-08T10:02:00Z"]').count(),
      1,
      "failure returning from expanded History to Needs you must retain its timestamp"
    );

    // Re-read remaining history rows after removing byronLineageRow and moving byronResolvedFailureRow.
    const unlinkedRowAfter = historyItems.nth(0);
    const graceRowAfter = historyItems.nth(1);

    // Unlinked historical job with only origin.people: ["Byron"] must NOT attach Byron's photo or avatar.
    assert.equal(await unlinkedRowAfter.locator(".job-avatar").count(), 0);
    assert.equal(await unlinkedRowAfter.locator("img.avatar-img").count(), 0);

    // #2907 ann-1aefc2df: avatars under 24 px show one initial, including Grace's photo fallback.
    assert.equal((await graceRowAfter.locator(".job-avatar").textContent())?.trim(), "G");
    assert.equal(await graceRowAfter.locator(".job-avatar img").count(), 0);

    // Every 22px avatar on /next/jobs reused the single 64px photo cache entry from the Sidebar.
    assert.equal(photo64Requests, 1, `expected 1 shared photo fetch across Sidebar + Jobs, got ${photo64Requests}`);

    // Log & command <pre> vertical spacing check on the Needs-you failed card.
    const logDisclosure = attentionSection.locator("details.job-log").first();
    await logDisclosure.locator("summary").click();
    const cmdPre = logDisclosure.locator("section.job-log pre");
    const logPre = logDisclosure.locator("> pre");
    const actionRow = logDisclosure.locator("> .job-row");
    await cmdPre.waitFor();
    await logPre.waitFor();
    await actionRow.waitFor();

    const spacing = await logDisclosure.evaluate((detailsEl) => {
      const cmd = detailsEl.querySelector("section.job-log pre")?.getBoundingClientRect();
      const log = detailsEl.querySelector(":scope > pre")?.getBoundingClientRect();
      const row = detailsEl.querySelector(":scope > .job-row")?.getBoundingClientRect();
      return cmd && log && row ? { cmdToLog: log.top - cmd.bottom, logToActions: row.top - log.bottom } : null;
    });
    assert.ok(spacing, "expected command <pre>, log <pre>, and action row rects");
    assert.ok(spacing.cmdToLog >= 6, `expected >= 6px gap between command and log <pre>, got ${spacing.cmdToLog}px`);
    assert.ok(
      spacing.logToActions >= 6,
      `expected >= 6px gap between log <pre> and Copy/Download buttons, got ${spacing.logToActions}px`
    );

    // 2. /next/jobs/:id (JobResult): heading shows Byron's photo, fallback timestamp, and preserves recorded launch-page origin.
    await attentionSection.getByRole("link", { name: "View job" }).first().click();
    await page.locator(".result-page h1").waitFor();
    await assertContainedAvatar(page.locator(".result-page header.heading .job-avatar"));
    assert.equal(
      await page.locator(".result-page header.heading time").getAttribute("datetime"),
      "2026-12-09T14:31:00Z"
    );
    const headingText = await page.locator(".result-page header.heading").textContent();
    assert.ok(headingText?.includes("Byron"), "expected input owner Byron in JobResult header");
    assert.ok(
      headingText?.includes("Alice"),
      `expected recorded launch-page origin Alice to be preserved: ${headingText}`
    );

    // 3. Quick Search palette (Search.svelte): shows Byron's photo and Grace's initials.
    await page.getByRole("button", { name: "Search" }).click();
    const searchDialog = page.locator("dialog.search-dialog[open]");
    await searchDialog.waitFor();
    const searchByron = searchDialog.locator("ul.search-results a", { hasText: "Byron" }).first();
    const searchGrace = searchDialog.locator("ul.search-results a", { hasText: "Grace Hopper" }).first();
    await assertContainedAvatar(searchByron.locator(".search-avatar"));
    // #2907 ann-1aefc2df: the 22 px search avatar also shows one initial.
    assert.equal((await searchGrace.locator(".search-avatar").textContent())?.trim(), "G");
    await searchDialog.getByRole("button", { name: "Close" }).click();

    // 4. Tasks Batch Analysis Picker (MultiSources) + Batch Review Sheet (BatchSheet) via in-app navigation.
    await page.locator("nav.sidebar").getByRole("link", { name: "Tasks", exact: true }).click();
    await page.getByRole("button", { name: "Run for several people" }).click();
    await page.locator("#batch-operation").selectOption("qc/coverage");
    const multiByron = page.locator(".batch-analysis-panel ul.people li", { hasText: "Byron" });
    await assertContainedAvatar(multiByron.locator(".source-avatar"));
    await multiByron.locator('input[type="checkbox"]').check();
    await page.getByRole("button", { name: "Review" }).click();
    const batchDialog = page.locator("dialog.batch-sheet[open]");
    await batchDialog.waitFor();
    await assertContainedAvatar(batchDialog.locator(".batch-avatar").first());
    await batchDialog.getByRole("button", { name: "Cancel" }).click();

    // 5. Person Tasks page (/next/tasks/<byron>) via in-app navigation: heading shows Byron's photo.
    await page.locator("nav.sidebar a.person-nav", { hasText: "Byron" }).click();
    await page.locator(`a[href="/next/tasks/byron-${slugFor(byronId)}"]`).click();
    await assertContainedAvatar(page.locator(".tasks-heading-title .tasks-avatar"));

    // 6. Genome Viewer track chooser (/next/viewer) via in-app navigation: Byron's track row shows Byron's photo.
    await page.locator("nav.sidebar").getByRole("link", { name: "Genome viewer" }).click();
    const byronTrack = page.locator("ul.track-list button.track-choice", { hasText: "byron.bam" });
    await assertContainedAvatar(byronTrack.locator(".track-avatar"));

    // Photo cache stayed at 1 fetch for the 64px thumbnail across Jobs, JobResult, Search, Batch, Tasks, and Viewer!
    assert.equal(
      photo64Requests,
      1,
      `expected 1 shared 64px photo fetch across all views, got ${photo64Requests} fetches`
    );
  }
);
