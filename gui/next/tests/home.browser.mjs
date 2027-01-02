import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { randomBytes } from "node:crypto";
import { once } from "node:events";
import { mkdir, rm, writeFile } from "node:fs/promises";
import { createServer as createHttpServer } from "node:http";
import { fileURLToPath } from "node:url";
import test, { after } from "node:test";
import { assertMainFits, launchBrowser as openBrowser, slugFor } from "./browser.mjs";
import { choosePersonAction } from "./person-menu.mjs";
import { startPreview } from "./preview.mjs";
import { advancePoll } from "./poll-clock.mjs";

const { toolTaskHref } = await import("../src/tasks/routes.ts");

const output = fileURLToPath(new URL("../../../out/next-home/", import.meta.url));
const editOutput = fileURLToPath(new URL("../../../out/w1/", import.meta.url));
const suggestionsOutput = fileURLToPath(new URL("../../../out/w1b/", import.meta.url));
const reviewOutput = fileURLToPath(new URL("../../../out/w1c/", import.meta.url));
const personId = "a".repeat(32);
const fileId = "b".repeat(64);
const personPage = `/next/people/${slugFor(personId)}`;
const fixtureLocation = "/fixture/sample/fixture.cram";

test(
  "#2873: bounded poll clock rejects late timers but permits delayed real delivery",
  { timeout: 20_000 },
  async (t) => {
    for (const intervalMs of [5_000, 8_000]) {
      await t.test(`timer interval ${intervalMs}ms`, async (t) => {
        let reads = 0;
        const server = createHttpServer((request, response) => {
          if (request.url !== "/poll") return response.end("<html><body></body></html>");
          setTimeout(() => {
            reads += 1;
            response.end("polled");
          }, 250);
        });
        server.listen(0, "127.0.0.1");
        await once(server, "listening");
        t.after(() => server.close());
        const url = `http://127.0.0.1:${server.address().port}`;
        const browser = await openBrowser(t);
        const page = await browser.newPage();
        await page.clock.install();
        await page.goto(url);
        await page.evaluate((interval) => {
          globalThis.setTimeout(() => void fetch("/poll"), interval);
        }, intervalMs);
        if (intervalMs === 5_000) {
          await advancePoll(page, () => reads, `${url}/poll`);
          assert.equal(reads, 1);
        } else {
          await assert.rejects(
            advancePoll(page, () => reads, `${url}/poll`),
            /Timeout 5000ms exceeded/
          );
          assert.equal(reads, 0, "An over-budget timer must not fire while waiting for real I/O");
        }
        // Both success and failure must resume the clock for subsequent UI work.
        await page.evaluate(() => new Promise((resolve) => globalThis.setTimeout(resolve, 25)));
      });
    }
  }
);

test(
  "#3032: advancePoll doesn't take a poll that is still unanswered for the next one",
  { timeout: 20_000 },
  async (t) => {
    let reads = 0;
    const server = createHttpServer((request, response) => {
      if (request.url !== "/poll") return response.end("<html><body></body></html>");
      reads += 1;
      server.emit("poll-received");
      setTimeout(() => response.end("polled"), 500);
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    t.after(() => server.close());
    const url = `http://127.0.0.1:${server.address().port}`;
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    await page.clock.install();
    await page.goto(url);
    const sent = page.waitForRequest(`${url}/poll`);
    void sent.catch(() => undefined);
    const received = once(server, "poll-received", {
      signal: globalThis.AbortSignal.any([t.signal, globalThis.AbortSignal.timeout(5_000)]),
    });
    void received.catch(() => undefined);
    await page.evaluate(() => {
      // Like the jobs store: the next poll is scheduled only once this one has been answered.
      const poll = async () => {
        await (await fetch("/poll")).text();
        globalThis.setTimeout(() => void poll(), 5_000);
      };
      void poll();
    });
    await sent;
    await received;
    assert.equal(reads, 1);
    await advancePoll(page, () => reads, `${url}/poll`);
    assert.equal(reads, 2);
  }
);

test(
  "#2009: the New UI fits touch viewports and keeps navigation keyboard accessible",
  { concurrency: 3 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const opsCache = new Map();
    const fetchOp = (opUrl) => {
      let entry = opsCache.get(opUrl);
      if (!entry) {
        entry = fetch(opUrl).then(async (response) => ({
          status: response.status,
          contentType: response.headers.get("content-type") ?? "application/json",
          body: await response.text(),
        }));
        opsCache.set(opUrl, entry);
      }
      return entry;
    };
    const alignment = {
      id: fileId,
      name: "fixture.cram",
      location: fixtureLocation,
      kind: "CRAM",
      size_bytes: 4096,
      status: "ready",
      build: "GRCh38",
      coverage: {
        job_id: "mobile-coverage",
        scope: "whole_file",
        sampled: true,
        mean_depth: 32,
        chromosomes: [
          ...Array.from({ length: 22 }, (_, index) => ({ name: `chr${index + 1}`, depth: 23 + index })),
          { name: "chrM", depth: 1150 },
        ],
      },
    };
    const job = {
      id: "mobile-running",
      op: "qc/coverage",
      status: "running",
      created: "2026-12-05T15:00:00Z",
      started: "2026-12-05T15:02:00Z",
    };
    const coverageJob = {
      ...job,
      id: alignment.coverage.job_id,
      status: "succeeded",
      result: { metrics: {}, outputs: [] },
    };
    const routes = [
      ["", "Library"],
      [`people/${slugFor(personId)}`, "Ada Lovelace"],
      ["add", "Add files"],
      ["jobs", "Jobs"],
      [`jobs/${coverageJob.id}`, /^Detailed Coverage/],
      ["tasks", "Tasks"],
      [`task/check/${slugFor(personId)}/${slugFor(fileId)}?tool=coverage`, "Check a genome file"],
      [`task/haplogroups/${slugFor(personId)}`, /^Ancestry and lineage/],
      [`task/microarray/${slugFor(personId)}`, /^Microarray files/],
      [`task/convert/${slugFor(personId)}`, /^Convert/],
      ["references/genomes", "Reference genomes"],
      ["references/data", "Reference data"],
      ["references/examples", /datasets/i],
      ["settings", "Settings"],
      ["programs", "Installed programs"],
      ["setup", "Welcome to WGS Extract"],
      ["learn", "Understand your genome"],
      ["learn/glossary", "Glossary", 2],
      ["viewer", "Genome viewer"],
    ];

    async function assertTapTarget(locator) {
      await locator.waitFor();
      assert.ok((await locator.boundingBox())?.height >= 44, `${await locator.textContent()} needs a 44px tap target`);
    }

    await Promise.all(
      [
        [375, 812],
        [414, 896],
        [768, 1024],
      ].map(([width, height]) =>
        t.test(`${width} × ${height}`, { timeout: 60_000 }, async () => {
          const page = await browser.newPage({
            viewport: { width, height },
            isMobile: true,
            hasTouch: true,
            deviceScaleFactor: 2,
          });
          try {
            await page.addInitScript(() => {
              globalThis.__GFC_API_TOKEN__ = "test-shell";
            });
            await page.route("**/v1/library?include_unlisted=1", (route) =>
              route.fulfill({
                json: {
                  version: "mobile",
                  people: [{ id: personId, name: "Ada Lovelace", files: [alignment] }],
                  unassigned: [],
                },
              })
            );
            await page.route("**/api/next/settings", (route) =>
              route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
            );
            await page.route("**/api/next/jobs?detail=1*", (route) =>
              route.fulfill({ json: { jobs: [job, coverageJob] } })
            );
            await page.route(`**/api/next/jobs/${coverageJob.id}?connect=1`, (route) =>
              route.fulfill({ json: coverageJob })
            );
            await page.route(`**/api/next/jobs/${coverageJob.id}/coverage`, (route) =>
              route.fulfill({ json: { summary: alignment.coverage } })
            );
            await page.route(/\/v1\/ops(?:\/[^?]+)?$/, async (route) => {
              const cached = await fetchOp(route.request().url());
              await route.fulfill({ status: cached.status, contentType: cached.contentType, body: cached.body });
            });

            await page.goto(`${url}/next/`);
            const menu = page.getByRole("button", { name: "Menu", exact: true, includeHidden: true });
            await assertTapTarget(menu);
            assert.equal(await menu.getAttribute("aria-expanded"), "false");
            await menu.press("Enter");
            const drawer = page.getByRole("dialog", { name: "Menu", exact: true });
            const close = drawer.getByRole("button", { name: "Close", exact: true });
            await assertTapTarget(close);
            assert.equal(await menu.getAttribute("aria-expanded"), "true");
            await drawer.getByRole("link", { name: /^Jobs/ }).waitFor();
            const railJob = drawer.getByRole("link", { name: /^Detailed Coverage/ });
            await railJob.waitFor();
            const railJobBox = await railJob.boundingBox();
            const nextNavBox = await drawer.getByRole("link", { name: "Tasks", exact: true }).boundingBox();
            assert.ok(railJobBox && nextNavBox, "Expected compact drawer .rail-job and following Tasks nav link boxes");
            assert.ok(
              railJobBox.height < 120,
              `Expected compact drawer .rail-job to stay compact vertically (< 120px), got ${railJobBox.height}px`
            );
            assert.ok(
              nextNavBox.y - (railJobBox.y + railJobBox.height) < 24,
              `Expected .rail-job not to push following nav link down (gap ${nextNavBox.y - (railJobBox.y + railJobBox.height)}px)`
            );
            assert.equal(await close.evaluate((element) => element === document.activeElement), true);
            await page.keyboard.press("Shift+Tab");
            assert.equal(await drawer.evaluate((element) => element.contains(document.activeElement)), true);
            await page.keyboard.press("Tab");
            assert.equal(await close.evaluate((element) => element === document.activeElement), true);
            await page.keyboard.press("Escape");
            await drawer.waitFor({ state: "hidden" });
            await page.waitForFunction(() => document.activeElement?.getAttribute("aria-expanded") === "false");

            await menu.tap();
            await drawer.getByRole("link", { name: /^Jobs/ }).tap();
            await page.waitForURL(/\/next\/jobs$/);
            await drawer.waitFor({ state: "hidden" });

            const search = page.getByRole("button", { name: "Search", exact: true });
            await assertTapTarget(search);
            await search.tap();
            const searchDialog = page.getByRole("dialog", { name: "Search people, files and tools" });
            const field = searchDialog.getByRole("searchbox");
            await field.waitFor();
            assert.ok(await field.evaluate((input) => parseFloat(globalThis.getComputedStyle(input).fontSize) >= 16));
            await searchDialog.getByRole("button", { name: "Close", exact: true }).tap();

            const main = page.getByRole("main");
            for (const [hash, title, level = 1] of routes) {
              await page.goto(`${url}/next/${hash}`);
              await main.getByRole("heading", { level, name: title }).waitFor();
              if (hash === "") await assertTapTarget(main.getByRole("link", { name: "Add files", exact: true }));
              if (hash.startsWith("people/")) {
                await main.getByText("Mitochondrial DNA (MT)", { exact: true }).waitFor();
                const files = main.getByRole("heading", { name: "Files", exact: true });
                const tasks = main.getByRole("heading", { name: "Do with this genome", exact: true });
                assert.ok((await files.boundingBox()).y < (await tasks.boundingBox()).y);
                const actions = main
                  .getByRole("group")
                  .filter({ hasText: "Remove from Genome…" })
                  .getByLabel("Actions for fixture.cram", { exact: true });
                await assertTapTarget(actions);
                await actions.tap();
                await assertTapTarget(main.getByRole("button", { name: /^Remove fixture\.cram from Genome/ }));
                await page.keyboard.press("Escape");
              }
              if (hash.startsWith("task/check/")) {
                await main.getByRole("heading", { name: "Before you run" }).waitFor();
                await main
                  .getByRole("region", { name: "Source" })
                  .getByRole("button", { name: "Change", exact: true })
                  .tap();
                const input = main.getByRole("textbox", { name: "Input file", exact: true });
                assert.ok(
                  await input.evaluate((field) => parseFloat(globalThis.getComputedStyle(field).fontSize) >= 16)
                );
              }
              if (hash === `jobs/${coverageJob.id}`) {
                await main.getByRole("region", { name: "Chromosome coverage", exact: true }).waitFor();
              }
              assert.ok(
                await page.evaluate(() => document.documentElement.scrollWidth <= globalThis.innerWidth),
                `${hash} overflows at ${width}px`
              );
              await assertMainFits(page).catch((error) => {
                throw new Error(`${hash} overflows at ${width}px`, { cause: error });
              });
            }
          } finally {
            await page.close();
          }
        })
      )
    );
  }
);

test(
  "#2102: Tasks batch analysis shares Y eligibility, checks the best files, and links outcomes",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    await page.clock.install();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const op = "qc/coverage";
    const file = (id, kind, index = "present", sex) => ({
      id,
      name: `${id}.${kind.toLowerCase()}`,
      kind,
      location: `/fixture/${id}.${kind.toLowerCase()}`,
      status: "ready",
      generation: "initial",
      readiness: { index },
      size_bytes: 400,
      ...(sex ? { y_sex_evidence: { value: sex, confidence: "high", method: "declared", declared: true } } : {}),
    });
    const people = [
      { id: "alex", name: "Alex", files: [file("alex", "BAM")] },
      { id: "gordon", name: "Gordon", files: [file("alternate", "BAM", "missing"), file("gordon", "CRAM")] },
      { id: "helen", name: "Helen", files: [file("helen", "VCF", "present", "Female")] },
      { id: "reginald", name: "Reginald", files: [file("reginald", "CRAM")] },
    ];
    const jobs = [];
    let finished = false;
    await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
      route.fulfill({ json: { version: "fixture", people, unassigned: [] } })
    );
    await page.route(`${url}/api/next/jobs?detail=1`, (route) =>
      route.fulfill({
        json: { jobs: jobs.map((job) => ({ ...job, status: finished ? "succeeded" : "running" })) },
      })
    );
    await page.route(`${url}/v1/ops/${op}`, (route) => {
      if (route.request().method() === "GET")
        return route.fulfill({
          json: {
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op,
            kind: "job",
            params: {
              properties: {
                input: { type: "string", format: "path" },
                outdir: { type: "string", format: "path" },
              },
            },
          },
        });
      const id = route.request().headers()["x-wgse-job-id"];
      jobs.push({ id, op, created: "2026-01-01", params: route.request().postDataJSON() });
      return route.fulfill({ status: 202, json: { id } });
    });
    const reviewIds = new Map();
    await page.route(`${url}/v1/estimate`, (route) => {
      const request = route.request();
      const { input, outdir } = request.postDataJSON().params;
      assert.equal(outdir, undefined);
      assert.equal(JSON.parse(decodeURIComponent(request.headers()["x-wgse-origin"])).surface, "batch");
      reviewIds.set(input, request.headers()["x-wgse-job-id"]);
      return route.fulfill({
        json: {
          ready: true,
          diagnostics: [],
          output_bytes: 10,
          temp_bytes: null,
          wall_time_class: "under_hour",
        },
      });
    });
    await page.route(new RegExp(`${url}/v1/jobs/[^/?]+$`), (route) => {
      const job = jobs.find(({ id }) => route.request().url().endsWith(`/${id}`));
      return route.fulfill({ json: { ...job, status: "succeeded", result: { metrics: { ard_mapped: 27.1 } } } });
    });
    await page.route(`${url}/v1/jobs/*?full=1`, (route) => {
      const job = jobs.find(({ id }) => new URL(route.request().url()).pathname.endsWith(`/${id}`));
      return route.fulfill({ json: job ?? {} });
    });
    await page.route(`${url}/api/next/jobs/*/current`, (route) => {
      const job = jobs.find(({ id }) => new URL(route.request().url()).pathname.endsWith(`/${id}/current`));
      return route.fulfill({ json: { ...job, current: true } });
    });
    const [library] = await Promise.all([
      page.waitForResponse(`${url}/v1/library?include_unlisted=1`),
      page.goto(`${url}/next/`),
    ]);
    assert.ok(library.ok());
    await page.locator("nav.sidebar").getByRole("link", { name: "Tasks", exact: true }).click();
    const opener = page.getByRole("button", { name: "Run for several people…" });
    const analysis = page.getByLabel("Analysis", { exact: true });
    await opener.focus();
    await opener.press("Enter");
    await analysis.and(page.locator(":focus")).waitFor();
    // The open form replaces the opener, and closing returns keyboard focus to it.
    await opener.waitFor({ state: "hidden" });
    const batchRegion = page.getByRole("region", { name: "Batch analysis" });
    await batchRegion.getByRole("button", { name: "Close", exact: true }).click();
    await opener.and(page.locator(":focus")).waitFor();
    await opener.press("Enter");
    await analysis.selectOption("lineage/y");
    assert.equal(await batchRegion.getByRole("checkbox", { name: "Helen" }).isDisabled(), true);
    await page.getByText(/Sample sex is recorded as female \(declared\)/).waitFor();
    await page
      .getByText(/Sex is unknown/)
      .first()
      .waitFor();
    await page.getByLabel("Analysis", { exact: true }).selectOption(op);
    const disabled = batchRegion.getByRole("checkbox", { name: "Helen" });
    assert.equal(await disabled.isDisabled(), true);
    await page.getByText("No compatible file for this analysis.").waitFor();
    await page.getByRole("option", { name: "Quick coverage estimate", exact: true }).waitFor({ state: "attached" });
    for (const name of ["Alex", "Gordon", "Reginald"]) await batchRegion.getByRole("checkbox", { name }).check();
    await page.getByRole("button", { name: "Review batch" }).click();
    const confirm = page.getByRole("dialog", { name: /Review batch: Quick coverage/ });
    await confirm.getByText("gordon.cram").waitFor(); // locator-guard: dynamic — fixture filename
    await confirm.getByText("30 bytes").waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    await confirm.getByText("Up to 3 hr").waitFor();
    assert.equal(await confirm.getByText(/unknown/i).count(), 0);
    assert.equal(jobs.length, 0);
    await confirm.getByRole("button", { name: "Start 3 jobs" }).click(); // locator-guard: dynamic — fixture batch count
    await confirm.waitFor({ state: "hidden" });
    const batchBar = page.getByRole("progressbar", { name: /Quick coverage estimate 1 of 3/ });
    await batchBar.waitFor();
    assert.equal(await batchBar.count(), 1);
    assert.equal(await page.getByRole("navigation", { name: "WGS Extract" }).locator("a.batch-live").count(), 1);
    await page.getByText("Batch results · 0 of 3 finished").click(); // locator-guard: dynamic — fixture batch count
    await page.getByRole("link", { name: "View job", exact: true }).nth(2).waitFor();
    finished = true;
    await page.clock.fastForward(5_000);
    await page.getByText("Batch results · 3 of 3 finished").waitFor(); // locator-guard: dynamic — fixture batch count
    await page.getByText("27.1× mean depth", { exact: true }).first().waitFor();
    const links = await page
      .getByRole("link", { name: "View result", exact: true })
      .evaluateAll((anchors) => anchors.map((a) => a.getAttribute("href")));
    assert.deepEqual(
      links,
      jobs.map(({ id }) => `/next/jobs/${id.slice(0, 8)}`)
    );
    assert.equal(jobs.length, 3);
    // contract: operations with fixed filenames must never overwrite another person's batch output.
    assert.ok(jobs.every(({ id, params }) => reviewIds.get(params.input) === id));
    assert.ok(jobs.every(({ params }) => !Object.hasOwn(params, "outdir")));
    await page.getByRole("button", { name: "Review batch" }).click();
    await confirm.getByText("Skipped · 3 with current results").waitFor();
    assert.equal(await confirm.getByRole("button", { name: "Start 0 jobs" }).isDisabled(), true); // locator-guard: dynamic — fixture batch count
    await page.keyboard.press("Escape");
    await page.getByRole("checkbox", { name: "Run again anyway" }).check();
    await page.getByRole("button", { name: "Review batch" }).click();
    await confirm.getByRole("button", { name: "Start 3 jobs" }).waitFor(); // locator-guard: dynamic — fixture batch count
    await assertMainFits(page);
  }
);

for (const cancel of [false, true])
  test(
    cancel
      ? "#2110: cancelling an ancestry batch stops a download whose receipt arrives late"
      : "#1993: a shared ancestry panel has one disclosed opt-in before any transfer or analysis",
    { timeout: 45_000 },
    async (t) => {
      const url = await startPreview(t);
      const browser = await openBrowser(t);
      const page = await browser.newPage();
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });
      const op = "ancestry/admixture";
      const panel = "example-ancestry-panel.npz";
      const origin = "https://public.example";
      const jobs = [];
      let downloads = 0;
      const transferRequested = Promise.withResolvers();
      const transferAccepted = Promise.withResolvers();
      const transferStopped = Promise.withResolvers();
      await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
        route.fulfill({
          json: {
            version: "fixture",
            unassigned: [],
            people: ["Alex", "Gordon"].map((name) => ({
              id: name,
              name,
              files: [
                {
                  id: `${name}-bam`,
                  name: `${name}.bam`,
                  kind: "BAM",
                  location: `/fixture/${name}.bam`,
                  readiness: { index: "present" },
                  status: "ready",
                  size_bytes: 4096,
                },
              ],
            })),
          },
        })
      );
      await page.route(`${url}/api/next/jobs?detail=1`, (route) => route.fulfill({ json: { jobs } }));
      await page.route(`${url}/api/next/references/download`, async (route) => {
        const body = route.request().postDataJSON();
        if (body.approval) {
          downloads++;
          transferRequested.resolve();
          if (cancel) await transferAccepted.promise;
          return route.fulfill({ json: { job: { id: "panel-transfer" } } });
        }
        return route.fulfill({
          json: {
            consent: {
              files: [panel],
              origins: [origin],
              folders: ["/fixture/reference"],
              approval: "panel-ticket",
              mode: "low",
              downloadBytes: 120,
            },
          },
        });
      });
      await page.route(`${url}/v1/jobs/panel-transfer`, (route) =>
        route.fulfill({ json: { id: "panel-transfer", status: "succeeded" } })
      );
      await page.route(`${url}/api/next/jobs/panel-transfer`, async (route) => {
        if (route.request().method() !== "DELETE") return route.fallback();
        await route.fulfill({ status: 200, json: { id: "panel-transfer", status: "cancelled" } });
        transferStopped.resolve();
      });
      await page.route(`${url}/v1/estimate`, (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
      await page.route(`${url}/v1/ops/${op}`, (route) => {
        if (route.request().method() === "GET")
          return route.fulfill({
            json: {
              summary: "Fixture operation",
              certification: "Tested",
              command: "fixture",
              op,
              kind: "job",
              params: {
                properties: {
                  input: { type: "string", format: "path" },
                  outdir: { type: "string", format: "path" },
                },
              },
            },
          });
        const id = route.request().headers()["x-wgse-job-id"];
        jobs.push({ id, op, created: "2026-01-01", status: "succeeded" });
        return route.fulfill({ status: 202, json: { id } });
      });
      await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
      await page.locator("nav.sidebar").getByRole("link", { name: "Tasks", exact: true }).click();
      await page.getByRole("button", { name: "Run for several people…" }).click();
      await page.getByLabel("Analysis", { exact: true }).selectOption(op);
      await page.getByRole("button", { name: "Select all", exact: true }).click();
      await page.getByRole("button", { name: "Review batch" }).click();
      const confirm = page.getByRole("dialog", { name: /^Review batch:/ });
      const approval = confirm.getByRole("checkbox");
      await approval.waitFor();
      assert.equal(await approval.count(), 1);
      const disclosure = await confirm.getByText(/Allow this batch/).innerText();
      assert.match(disclosure, new RegExp(`${panel} from ${origin}`));
      assert.match(disclosure, /\/fixture\/reference.*120 bytes.*Network mode is Low/);
      const start = confirm.getByRole("button", { name: "Start 2 jobs" }); // locator-guard: dynamic — fixture batch count
      assert.equal(await start.isDisabled(), true);
      assert.equal(downloads + jobs.length, 0);
      await approval.check();
      await start.click();
      if (cancel) {
        await transferRequested.promise;
        await page.getByText("A batch is running.", { exact: false }).waitFor();
        await page.getByRole("button", { name: "Cancel remaining" }).click();
        transferAccepted.resolve();
        await transferStopped.promise;
        await page.getByText("Batch results · 0 of 2 finished").click(); // locator-guard: dynamic — fixture batch count
        await page.getByText("Gordon · Cancelled").waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
        assert.equal(jobs.length, 0);
      } else {
        await page.getByText("Batch results · 2 of 2 finished").waitFor(); // locator-guard: dynamic — fixture batch count
      }
      assert.equal(downloads, 1);
    }
  );

test(
  "#2110: Cancel remaining stops running and queued jobs without launching unchecked work",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const op = "qc/coverage";
    const jobs = [];
    const thirdCheck = Promise.withResolvers();
    const finishCheck = Promise.withResolvers();
    t.after(() => finishCheck.resolve());
    const people = ["A", "B", "C"].map((name) => ({
      id: name,
      name,
      files: [
        {
          id: `${name}-bam`,
          name: `${name}.bam`,
          kind: "BAM",
          location: `/fixture/${name}.bam`,
          readiness: { index: "present" },
          status: "ready",
          size_bytes: 4096,
        },
      ],
    }));
    await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
      route.fulfill({ json: { version: "fixture", unassigned: [], people } })
    );
    await page.route(`${url}/api/next/jobs?detail=1`, (route) => route.fulfill({ json: { jobs } }));
    await page.route(new RegExp(`${url}/api/next/jobs/[^/?]+$`), (route) => {
      const job = jobs.find(({ id }) => route.request().url().endsWith(`/${id}`));
      if (!job || route.request().method() !== "DELETE") return route.fallback();
      job.status = "cancelled";
      return route.fulfill({ json: job });
    });
    await page.route(`${url}/v1/estimate`, async (route) => {
      if (jobs.length === 2) {
        thirdCheck.resolve();
        await finishCheck.promise;
      }
      return route.fulfill({ json: { ready: true, diagnostics: [] } }).catch(() => undefined);
    });
    await page.route(`${url}/v1/ops/${op}`, (route) => {
      if (route.request().method() === "GET")
        return route.fulfill({
          json: {
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op,
            kind: "job",
            params: {
              properties: {
                input: { type: "string", format: "path" },
                outdir: { type: "string", format: "path" },
              },
            },
          },
        });
      const id = route.request().headers()["x-wgse-job-id"];
      jobs.push({ id, op, created: "2026-01-01", status: jobs.length ? "queued" : "running" });
      return route.fulfill({ status: 202, json: { id } });
    });
    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    await page.locator("nav.sidebar").getByRole("link", { name: "Tasks", exact: true }).click();
    await page.getByRole("button", { name: "Run for several people…" }).click();
    await page.getByLabel("Analysis", { exact: true }).selectOption(op);
    await page.getByRole("button", { name: "Select all", exact: true }).click();
    await page.getByRole("button", { name: "Review batch" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Start 3 jobs" }).click(); // locator-guard: dynamic — fixture batch count
    await thirdCheck.promise;
    await page.getByRole("button", { name: "Cancel remaining" }).click();
    finishCheck.resolve();
    await page.getByText("Batch results · 0 of 3 finished").click(); // locator-guard: dynamic — fixture batch count
    for (const name of ["A", "B", "C"]) await page.getByText(`${name} · Cancelled`, { exact: true }).waitFor();
    assert.equal(jobs.length, 2);
  }
);

for (const reload of [false, true])
  test(
    reload
      ? "#2110: a delayed analysis batch is fully queued and survives reload"
      : "#2110: missing local data needs a decision; the server's cancellations keep their reason",
    { timeout: 45_000 },
    async (t) => {
      const url = await startPreview(t);
      const browser = await openBrowser(t);
      const page = await browser.newPage();
      if (!reload) await page.clock.install();
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });
      const op = "lineage/y";
      const jobs = [];
      let preflightMissing = true;
      const people = ["A", "B", "C"].map((name) => ({
        id: name,
        name,
        files: [
          {
            id: `${name}-bam`,
            name: `${name}.bam`,
            kind: "BAM",
            location: `/fixture/${name}.bam`,
            readiness: { index: "present", catalog_reference: "missing" },
            ref: "catalog",
            status: "ready",
            size_bytes: 4096,
          },
        ],
      }));
      await page.route(`${url}/api/manifest`, (route) => route.fulfill({ json: { localizationCode: "en" } }));
      await page.route(`${url}/api/next/settings`, (route) =>
        route.fulfill({
          json: {
            ui: "next",
            workspace: "/fixture",
            bundleWorkspace: "/fixture/app",
            path: "/fixture/config.toml",
            target: "/fixture/config.toml",
            network: { consent: "deferred", mode: "off", detectedCost: "unknown", allowUpdateChecks: false },
            values: { keep_awake: false },
          },
        })
      );
      await page.route(`${url}/v1/disks`, (route) => route.fulfill({ json: { disks: [] } }));
      await page.route(`${url}/v1/jobs?source=*`, (route) => route.fulfill({ json: { jobs: [] } }));
      await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
        route.fulfill({ json: { version: "fixture", unassigned: [], people } })
      );
      await page.route(`${url}/api/next/jobs?detail=1`, (route) => route.fulfill({ json: { jobs } }));
      await page.route(`${url}/v1/estimate`, (route) => {
        const missing = preflightMissing && route.request().postDataJSON().params.input.endsWith("/A.bam");
        return route.fulfill({
          json: {
            ready: !missing,
            diagnostics: missing
              ? [
                  {
                    code: "analysis_data_missing",
                    severity: "error",
                    message: "Missing local analysis data: Yleaf prediction tables.",
                  },
                ]
              : [],
          },
        });
      });
      await page.route(`${url}/v1/ops/${op}`, (route) =>
        route.fulfill({
          json: {
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op,
            kind: "job",
            params: {
              properties: {
                input: { type: "string", format: "path" },
                outdir: { type: "string", format: "path" },
              },
            },
          },
        })
      );
      await page.route(`${url}/v1/jobs/analysis-batch`, (route) => {
        const request = route.request().postDataJSON();
        for (const { id } of request.jobs) jobs.push({ id, op: request.op, created: "2026-01-01", status: "queued" });
        return route.fulfill({ status: 202, json: { ids: jobs.map(({ id }) => id) } });
      });
      await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
      await page.locator("nav.sidebar").getByRole("link", { name: "Tasks", exact: true }).click();
      await page.getByRole("button", { name: "Run for several people…" }).click();
      await page.getByLabel("Analysis", { exact: true }).selectOption(op);
      await page.getByRole("button", { name: "Select all", exact: true }).click();
      const review = page.getByRole("button", { name: "Review batch" });
      const confirm = page.getByRole("dialog");
      await review.click();
      await confirm.getByText("Missing local analysis data: Yleaf prediction tables.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
      await confirm.getByRole("button", { name: "Start 2 jobs" }).waitFor(); // locator-guard: dynamic — fixture batch count
      await confirm.getByRole("button", { name: "Cancel" }).click();
      preflightMissing = false;
      await review.click();
      const queuedSnapshot = page.waitForResponse(
        (response) => response.url() === `${url}/api/next/jobs?detail=1` && jobs.length === 3
      );
      await confirm.getByRole("button", { name: "Start 3 jobs" }).click(); // locator-guard: dynamic — fixture batch count
      await queuedSnapshot;
      await page.getByText("Batch results · 0 of 3 finished").click(); // locator-guard: dynamic — fixture batch count
      await page.getByRole("link", { name: "View job", exact: true }).nth(2).waitFor();
      for (const name of ["A", "B", "C"]) await page.getByText(`${name} · Queued`, { exact: true }).waitFor();
      if (reload) {
        await page.goto(`${url}/next/jobs`);
        await page.reload();
        await page.getByRole("button", { name: "Cancel", exact: true }).nth(2).waitFor();
      } else {
        Object.assign(jobs[0], {
          status: "failed",
          error: { code: "public_data_missing", message: "Fixture asset unavailable." },
        });
        for (const job of jobs.slice(1))
          Object.assign(job, {
            status: "cancelled",
            error: { code: "public_data_missing", message: "Cancelled because this batch needs the fixture asset." },
          });
        const updatedSnapshot = page.waitForResponse(`${url}/api/next/jobs?detail=1`);
        await page.clock.fastForward(5_000);
        await updatedSnapshot;
        await page.getByText("Cancelled because this batch needs the fixture asset.", { exact: true }).nth(1).waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
      }
      assert.equal(jobs.length, 3);
    }
  );

test("#1993: Library batch indexes take one confirmation and preserve failures", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await openBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
  await page.clock.install();
  page.setDefaultTimeout(20_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  const missing = { index: "missing" };
  let diagnoses = 0;
  let jobsPolls = 0;
  const file = (id, name, readiness = missing) => ({
    id,
    name,
    readiness,
    kind: "VCF",
    status: "ready",
    location: `/fixture/${name}`,
    size_bytes: 300,
  });
  let finished = false;
  const jobs = [];
  await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
    route.fulfill({
      json: {
        version: "fixture",
        people: [
          {
            id: "ada",
            name: "Ada",
            files: [
              file("good", "good.vcf.gz", finished ? { index: "present" } : missing),
              file("cut", "cut.vcf.gz", {
                ...missing,
                variant_problem: "The BGZF end marker is missing.",
                variant_check_pending: true,
              }),
              file("merged", "merged.vcf.gz", {
                ...missing,
                variant_problem: "The merge is cut off.",
                possible_source_names: ["source-a.vcf.gz", "source-b.vcf.gz"],
              }),
            ],
          },
          {
            id: "bea",
            name: "Bea",
            files: [
              file("failed", "failed.vcf.gz"),
              file("locked", "locked.vcf.gz", { ...missing, index_blocker: "The file's folder isn't writable." }),
            ],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route(`${url}/api/next/jobs?detail=1`, (route) => {
    jobsPolls += 1;
    return route.fulfill({ json: { jobs } });
  });
  await page.route(`${url}/v1/estimate`, (route) => {
    if (route.request().postDataJSON().params.input.endsWith("/cut.vcf.gz")) {
      diagnoses++;
      return route.fulfill({
        json: { ready: false, diagnostics: [{ code: "variant_truncated", message: "The last record is at 5:20." }] },
      });
    }
    return route.fulfill({ json: { ready: true, diagnostics: [] } });
  });
  await page.route(`${url}/v1/ops/vcf/index`, (route) => {
    const id = route.request().headers()["x-wgse-job-id"];
    jobs.push({ id, op: "vcf/index", status: "queued", created: "2026-01-01" });
    return route.fulfill({ status: 202, json: { id } });
  });
  await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
  const quick = page.getByRole("button", { name: "Fix 2 quick ones" });
  await quick.waitFor();
  const scoped = page
    .getByRole("row")
    .filter({ has: page.getByRole("link", { name: "Ada", exact: true }) }) // locator-guard: dynamic — fixture person name
    .getByRole("button", { name: "Fix 1 quick one" });
  await scoped.focus();
  await page.keyboard.press("Enter");
  const confirm = page.getByRole("dialog", { name: "Make Library indexes" });
  await confirm.getByRole("button", { name: "Start 1 job" }).waitFor(); // locator-guard: dynamic — fixture batch count
  assert.equal(await confirm.getByText("failed.vcf.gz").count(), 0); // locator-guard: dynamic — fixture filename
  await page.keyboard.press("Escape");
  await scoped.and(page.locator(":focus")).waitFor();

  await quick.focus();
  await page.keyboard.press("Enter");
  const startBatch = confirm.getByRole("button", { name: "Start 2 jobs" }); // locator-guard: dynamic — fixture batch count
  await startBatch.waitFor();
  await confirm.getByText("Nothing to fix · 1 with ready source files").waitFor(); // locator-guard: dynamic — composed fixture counts
  await confirm.getByText("2 need a decision").click(); // locator-guard: dynamic — fixture-derived count
  await confirm.getByText("The file's folder isn't writable.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
  await confirm.getByText("The BGZF end marker is missing.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
  assert.equal(diagnoses, 0);
  assert.equal(jobs.length, 0);
  await startBatch.focus();
  await page.keyboard.press("Enter");
  await confirm.waitFor({ state: "hidden" });
  const batchBar = page.getByRole("progressbar", { name: "Indexing 1 of 2" }); // locator-guard: dynamic — fixture-derived count
  await batchBar.waitFor();
  assert.equal(await batchBar.count(), 1);
  assert.equal(await page.getByRole("navigation", { name: "WGS Extract" }).locator("a.batch-live").count(), 0);
  await page.getByText("Batch results · 0 of 2 finished").waitFor(); // locator-guard: dynamic — fixture batch count
  await page.getByText("Batch results · 0 of 2 finished").click(); // locator-guard: dynamic — fixture batch count
  await page.getByRole("link", { name: "View job" }).nth(1).waitFor();
  finished = true;
  jobs[0].status = "succeeded";
  jobs[1].status = "failed";
  jobs[1].error = { message: "Positions are out of order." };
  await advancePoll(page, () => jobsPolls, `${url}/api/next/jobs?detail=1`);
  await page.getByText("Batch results · 1 of 2 finished").waitFor(); // locator-guard: dynamic — fixture batch count
  const failure = page.getByRole("listitem").filter({ hasText: "Positions are out of order." });
  await failure.getByRole("button", { name: "Review fix" }).click();
  const review = page.getByRole("dialog", { name: "Review fix" });
  await review.getByText("Positions are out of order.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
  await review.getByRole("button", { name: "Review missing index…" }).waitFor();
  await review.getByRole("button", { name: "Close" }).click();
  await page
    .getByRole("row")
    .filter({ has: page.getByRole("link", { name: "Ada", exact: true }) }) // locator-guard: dynamic — fixture person name
    .getByText("2 files need a fix", { exact: true })
    .waitFor();
  await page.getByText("All files", { exact: true }).click();
  await page.getByRole("row").filter({ hasText: "good.vcf.gz" }).getByText("Ready", { exact: true }).waitFor();
  await page.getByRole("row").filter({ hasText: "failed.vcf.gz" }).getByText("Needs index", { exact: true }).waitFor();
  await page.getByText("People", { exact: true }).click();
  await page.locator(".library-notice").getByRole("button", { name: "Review fix" }).click();
  await review.getByText("This variant file may be incomplete or damaged", { exact: true }).waitFor();
  await review.getByText("Technical details", { exact: true }).click();
  await review.getByText("The last record is at 5:20.", { exact: false }).waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
  assert.equal(diagnoses, 1);
  await review.getByRole("button", { name: "Close" }).click();
  await assertMainFits(page);
});

test(
  "#2009: Library Review fix queues a large plain VCF instead of stopping at 16 MiB",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const name = "nucleus_dna_download.vcf";
    const input = `/fixture/${name}`;
    const jobs = [];
    await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
      route.fulfill({
        json: {
          version: "fixture",
          people: [
            {
              id: "ada",
              name: "Ada",
              files: [
                {
                  id: "variants",
                  kind: "VCF",
                  name,
                  location: input,
                  size_bytes: 35_000_000,
                  status: "ready",
                  readiness: {
                    plain_vcf: true,
                    quick_compress: true,
                    repairs: [{ op: "vcf/compress", path: input, params: { input, new_copy: true } }],
                  },
                },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) => route.fulfill({ json: { jobs } }));
    await page.route(`${url}/v1/estimate`, (route) =>
      route.fulfill({
        json: { ready: true, diagnostics: [], output_bytes: 42_000_000 },
      })
    );
    await page.route(`${url}/v1/ops/vcf/compress`, (route) => {
      const params = route.request().postDataJSON();
      if (params.input !== input || params.new_copy !== true) return route.fulfill({ status: 400, json: {} });
      const id = route.request().headers()["x-wgse-job-id"];
      jobs.push({ id, op: "vcf/compress", status: "queued", created: "2026-01-01", kind: "job", output_count: 0 });
      return route.fulfill({ status: 202, json: { id } });
    });
    await page.goto(`${url}/next/people/${slugFor("ada")}`, { waitUntil: "domcontentloaded" });
    await page.locator(".library-notice").getByRole("button", { name: "Review fix" }).click();
    const review = page.getByRole("dialog", { name: "Review fix" });
    await review.getByRole("button", { name: "Review compressed copy…" }).click();
    const confirmation = page.getByRole("dialog", { name: "Make a compressed copy?" });
    await confirmation.getByText(/Estimated disk space for the copy and index/).waitFor();
    await confirmation.getByText(/original isn’t changed\./).waitFor();
    await mkdir(output, { recursive: true });
    await page.screenshot({ path: `${output}large-vcf-recovery-${browser.browserType().name()}.png` });
    assert.equal(jobs.length, 0);
    await confirmation.getByRole("button", { name: "Queue copy and index" }).click();
    await review.getByText("Copy and index queued.").waitFor();
    assert.equal(
      await review.getByRole("link", { name: "View job" }).getAttribute("href"),
      `/next/jobs/${jobs[0].id.slice(0, 8)}`
    );
  }
);

test(
  "#2104: Library batch reserves unconfirmed writes and does not blame a replacement file",
  { timeout: 65_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    await page.clock.install();
    page.setDefaultTimeout(20_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const jobs = [];
    const attempts = [];
    let another = false;
    let replaced = false;
    let streams = 0;
    let jobsPolls = 0;
    page.on("request", (request) => {
      if (/\/v1\/jobs\/[^/]+\/events/.test(request.url())) streams++;
    });
    const file = (id, name, generation, indexed = false) => ({
      id,
      name,
      generation,
      kind: "VCF",
      status: "ready",
      location: `/fixture/${id}.vcf.gz`,
      size_bytes: 300,
      readiness: { index: indexed ? "present" : "missing" },
    });
    await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
      route.fulfill({
        json: {
          version: "fixture",
          people: [
            {
              id: "ada",
              name: "Ada",
              files: [
                file("a", replaced ? "replacement.vcf.gz" : "original.vcf.gz", replaced ? "a2" : "a1"),
                ...(another ? [file("b", "second.vcf.gz", "b1", replaced)] : []),
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route(`${url}/api/next/jobs?detail=1`, (route) => {
      jobsPolls += 1;
      return route.fulfill({ json: { jobs } });
    });
    await page.route(
      (target) => target.origin === url && /^\/v1\/jobs\/(?!events$)[^/]+$/.test(target.pathname),
      (route) => route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
    );
    await page.route(`${url}/v1/estimate`, (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
    await page.route(`${url}/v1/ops/vcf/index`, (route) => {
      const request = route.request();
      const id = request.headers()["x-wgse-job-id"];
      attempts.push({ id, input: request.postDataJSON().input });
      if (attempts.length === 1) return route.fulfill({ status: 503 });
      jobs.push({ id, op: "vcf/index", status: "running", created: "2026-01-01" });
      return route.fulfill({ status: 202, json: { id } });
    });
    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    const quick = page.locator(".library-notice").getByRole("button", { name: "Fix 1 quick one" });
    const sheet = page.getByRole("dialog", { name: "Make Library indexes" });
    await quick.click();
    await sheet.getByRole("button", { name: "Start 1 job" }).click(); // locator-guard: dynamic — fixture batch count
    const batchResults = page.getByText("Batch results · 0 of 1 finished"); // locator-guard: dynamic — fixture batch count
    await batchResults.click();
    await page.getByText("Submission unconfirmed", { exact: false }).waitFor();
    await quick.waitFor({ state: "hidden" });

    another = true;
    jobs.push({
      id: "refresh-library",
      op: "reads/index",
      status: "succeeded",
      created: "2026-01-01",
      finished: "2099-01-01",
    });
    await advancePoll(page, () => jobsPolls, `${url}/api/next/jobs?detail=1`);
    await quick.click();
    await sheet.getByText("second.vcf.gz").waitFor(); // locator-guard: dynamic — fixture filename
    await sheet.getByRole("button", { name: "Start 1 job" }).click(); // locator-guard: dynamic — fixture batch count
    await page
      .getByRole("listitem")
      .filter({ hasText: "second.vcf.gz" })
      .getByRole("link", { name: "View job" })
      .waitFor();
    const retry = page.getByRole("button", { name: "Retry submission" });
    await retry.click();
    await page.getByRole("listitem").filter({ hasText: "original.vcf.gz" }).getByText("Ada · Running").waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
    assert.deepEqual(
      attempts.map(({ input }) => input),
      ["/fixture/a.vcf.gz", "/fixture/b.vcf.gz", "/fixture/a.vcf.gz"]
    );
    assert.equal(attempts[2].id, attempts[0].id);

    replaced = true;
    jobs.find(({ id }) => id === attempts[1].id).status = "succeeded";
    await advancePoll(page, () => jobsPolls, `${url}/api/next/jobs?detail=1`);
    await page.getByText("All files", { exact: true }).click();
    await page.getByRole("row").filter({ hasText: "replacement.vcf.gz" }).waitFor();
    await page.getByText("People", { exact: true }).click();
    const original = jobs.find(({ id }) => id === attempts[0].id);
    original.status = "failed";
    original.error = { message: "The old copy had unsorted positions." };
    await advancePoll(page, () => jobsPolls, `${url}/api/next/jobs?detail=1`);
    await page.getByText("The old copy had unsorted positions.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    await quick.waitFor();
    assert.equal(streams, 0);
  }
);

test(
  "#1993: Library batch offers compressed copies and lists each linked pair once",
  { timeout: 40_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    const reviewChunks = [];
    page.on("request", (request) => {
      const path = new URL(request.url()).pathname;
      const match = /\/assets\/(BatchSheet|FixReview)-[^/]+\.js$/.exec(path);
      if (match) reviewChunks.push(match[1]);
    });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    let published = false;
    const jobs = [];
    const file = (id, name, readiness, copy) => ({
      id,
      name,
      generation: id,
      kind: "VCF",
      status: "ready",
      location: `/fixture/${name}`,
      size_bytes: 300,
      readiness,
      compressed_copy_id: copy,
    });
    const a = file("a", "calls.vcf", { quick_compress: true });
    const b = file("b", "other.vcf", { quick_compress: true });
    const empty = file("empty", "empty.vcf.gz", { variant_problem: "This file is empty (0 bytes)." });
    await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
      route.fulfill({
        json: {
          version: "fixture",
          people: [
            {
              id: "ada",
              name: "Ada",
              files: published
                ? [
                    file("a", "calls.vcf", {}, "ac"),
                    file("ac", "calls.vcf.gz", { index: "present" }),
                    file("b", "other.vcf", {}, "bc"),
                    file("bc", "other.vcf.gz", { index: "present" }),
                    empty,
                    file("c", "already.vcf", {}, "cc"),
                    file("cc", "already.vcf.gz", { index: "missing" }),
                  ]
                : [a, b, empty],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route(`${url}/api/next/jobs?detail=1`, (route) => route.fulfill({ json: { jobs } }));
    await page.route(`${url}/v1/estimate`, (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
    await page.route(`${url}/v1/ops/vcf/compress`, (route) => {
      const request = route.request();
      assert.equal(request.postDataJSON().new_copy, true); // contract: never overwrite existing files.
      const id = request.headers()["x-wgse-job-id"];
      jobs.push({ id, op: "vcf/compress", status: "succeeded", created: "2026-01-01", finished: "2099-01-01" });
      if (jobs.length === 2) published = true;
      return route.fulfill({ status: 202, json: { id } });
    });
    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    const fixQuick = page.locator(".library-notice").getByRole("button", { name: "Fix 2 quick ones" });
    await fixQuick.waitFor();
    assert.deepEqual(reviewChunks, [], "Library startup must not load either review dialog");
    await fixQuick.click();
    const sheet = page.getByRole("dialog", { name: "Fix Library files" });
    await sheet.getByText("calls.vcf.gz and its index (.tbi or .csi) beside the original").waitFor();
    assert.deepEqual(reviewChunks, ["BatchSheet"]);
    await sheet.getByText("other.vcf.gz and its index (.tbi or .csi) beside the original").waitFor();
    await sheet.getByRole("button", { name: "Start 2 jobs" }).click(); // locator-guard: dynamic — fixture batch count
    const library = page.getByRole("table", { name: "Library", exact: true });
    const adaRow = library.getByRole("row").filter({ has: page.getByRole("link", { name: "Ada", exact: true }) }); // locator-guard: dynamic — fixture person name
    await adaRow.getByText("4 VCF", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    await page.getByText("2 files can’t be used yet", { exact: true }).waitFor();
    await page.getByText("All files", { exact: true }).click();
    for (const original of ["calls.vcf", "other.vcf"]) {
      const copy = `${original}.gz`;
      const row = library.getByRole("row").filter({ has: page.getByText(original, { exact: true }) });
      await row.getByRole("button", { name: `Open ${copy} in genome viewer`, exact: true }).waitFor();
      assert.equal(await library.getByText(copy, { exact: true }).count(), 0);
    }
    await page.locator(".library-notice").getByRole("button", { name: "Review fix" }).click();
    const review = page.getByRole("dialog", { name: "Review fix" });
    await review.getByText("This file is empty (0 bytes).").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    assert.deepEqual(reviewChunks, ["BatchSheet", "FixReview"]);
    await review.getByRole("button", { name: "Hide from Library" }).waitFor();
    await review.getByRole("button", { name: "Close" }).click();
    await review.waitFor({ state: "detached" });
    const grouped = page.getByRole("row").filter({ has: page.getByText("already.vcf", { exact: true }) }); // locator-guard: dynamic — fixture filename
    await grouped.getByLabel("Actions for already.vcf").click();
    await grouped.getByRole("button", { name: "Review fix" }).click();
    await review.getByText("already.vcf.gz", { exact: true }).filter({ visible: true }).waitFor(); // locator-guard: dynamic — fixture filename
    await review.getByRole("button", { name: "Review missing index…" }).waitFor();
    assert.deepEqual(reviewChunks, ["BatchSheet", "FixReview"]);
  }
);

test(
  "#2176: Library quick fix and Review fix sort an unsorted VCF and list the sorted copy",
  { timeout: 65_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    page.setDefaultTimeout(20_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    let published = false;
    const jobs = [];
    const unsortedPath = "/fixture/unsorted.vcf.gz";
    const sortedPath = "/fixture/unsorted_sorted.vcf.gz";
    await page.route(`${url}/v1/library?include_unlisted=1`, (route) =>
      route.fulfill({
        json: {
          version: "fixture",
          people: [
            {
              id: "ada",
              name: "Ada",
              files: published
                ? [
                    {
                      id: "u",
                      name: "unsorted.vcf.gz",
                      generation: "u1",
                      kind: "VCF",
                      status: "ready",
                      location: unsortedPath,
                      size_bytes: 512,
                      readiness: {
                        coordinate_sorted: false,
                        index_blocker: "A sorted file with this name already exists. It won't be replaced.",
                      },
                    },
                    {
                      id: "s",
                      name: "unsorted_sorted.vcf.gz",
                      generation: "s1",
                      kind: "VCF",
                      status: "ready",
                      location: sortedPath,
                      size_bytes: 480,
                      source_ids: ["u"],
                      sources_complete: true,
                      readiness: { index: "present" },
                    },
                  ]
                : [
                    {
                      id: "u",
                      name: "unsorted.vcf.gz",
                      generation: "u1",
                      kind: "VCF",
                      status: "ready",
                      location: unsortedPath,
                      size_bytes: 512,
                      readiness: {
                        coordinate_sorted: false,
                        quick_sort: true,
                        repairs: [
                          { op: "vcf/sort", path: unsortedPath, params: { input: unsortedPath, new_copy: true } },
                        ],
                      },
                    },
                  ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) => route.fulfill({ json: { jobs } }));
    await page.route(`${url}/v1/estimate`, (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], output_bytes: 1_200_000 } })
    );
    await page.route(`${url}/v1/ops/vcf/sort`, (route) => {
      const params = route.request().postDataJSON();
      assert.equal(params.input, unsortedPath);
      assert.equal(params.new_copy, true);
      const id = route.request().headers()["x-wgse-job-id"];
      jobs.push({ id, op: "vcf/sort", status: "succeeded", created: "2026-01-01", finished: "2099-01-01" });
      published = true;
      return route.fulfill({ status: 202, json: { id } });
    });

    // Individual Review fix dialog offers "Sort and index…" and confirms before queueing.
    await page.goto(`${url}/next/people/${slugFor("ada")}`, { waitUntil: "domcontentloaded" });
    await page.locator(".library-notice").getByRole("button", { name: "Review fix" }).click();
    const review = page.getByRole("dialog", { name: "Review fix" });
    await review.getByRole("button", { name: "Sort and index…" }).click();
    const confirm = page.getByRole("dialog", { name: "Sort and index this VCF?" });
    await confirm.getByText(/unsorted_sorted\.vcf\.gz and its index/).waitFor();
    await confirm.getByText(/Estimated disk space for the copy and index/).waitFor();
    await confirm.getByRole("button", { name: "Cancel" }).click();
    await review.getByRole("button", { name: "Close" }).click();

    // Library batch quick fix queues vcf/sort and lists the sorted copy once finished.
    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    await page.locator(".library-notice").getByRole("button", { name: "Fix 1 quick one" }).click();
    const sheet = page.getByRole("dialog", { name: "Fix Library files" });
    await sheet.getByText("unsorted_sorted.vcf.gz and its index (.tbi or .csi) beside the original").waitFor();
    await sheet.getByRole("button", { name: "Start 1 job" }).click(); // locator-guard: dynamic — fixture batch count
    const library = page.getByRole("table", { name: "Library", exact: true });
    await library
      .getByRole("row")
      .filter({ has: page.getByRole("link", { name: "Ada", exact: true }) }) // locator-guard: dynamic — fixture person name
      .getByText("2 VCF", { exact: true }) // locator-guard: dynamic — formatted fixture measurement or count
      .waitFor();
    await library.getByRole("link", { name: "Ada", exact: true }).click(); // locator-guard: dynamic — fixture person name
    await page.getByRole("listitem").getByText("unsorted_sorted.vcf.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    assert.equal(jobs.length, 1);
    assert.equal(jobs[0].op, "vcf/sort");
  }
);

test(
  "#1993: tool output folders keep separator spacing and failed receipts show the reported error",
  { timeout: 30_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    page.setDefaultTimeout(8_000);
    await page.route("**/v1/jobs/fixture-middot", (route) =>
      route.fulfill({
        json: {
          id: "fixture-middot",
          op: "reads/realign",
          status: "failed",
          error: { message: "Output folder unavailable" },
        },
      })
    );

    await page.goto(`${url}/next/task/align`, { waitUntil: "domcontentloaded" });
    await page.getByText("All options", { exact: true }).click();
    const folder = page.getByRole("textbox", { name: "Output folder" });
    await folder.fill("/fixtures/output");
    await page.getByText("Realigned BAM or CRAM · /fixtures/output", { exact: true }).waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings

    await page.goto(`${url}/next/task/align?receipt=fixture-middot`);
    const receipt = page.getByRole("region", { name: "Job receipt" });
    await receipt.getByRole("status").getByText("Failed", { exact: true }).waitFor();
    await receipt.getByText("Output folder unavailable", { exact: true }).waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
  }
);

for (const width of [1512, 390]) {
  test(
    `#1993, #2887: route navigation and the skip link skip the top bar at ${width}px without outlining the whole page`,
    { timeout: 25_000 },
    async (t) => {
      const url = await startPreview(t);
      const browser = await openBrowser(t);
      const page = await browser.newPage({ viewport: { width, height: 900 } });
      await page.goto(`${url}/next/`);
      const main = page.getByRole("main");
      if (width === 390) await page.getByRole("button", { name: "Menu", exact: true }).click();
      await page.getByRole("link", { name: "Tasks", exact: true }).click();
      await main.getByRole("heading", { name: "Tasks" }).waitFor();
      const focusTarget = main.and(page.locator(":focus")).or(main.locator(":focus"));
      await focusTarget.waitFor({ state: "attached" });
      assert.equal(await focusTarget.evaluate((element) => globalThis.getComputedStyle(element).outlineStyle), "none");
      await page.keyboard.press("Tab");
      const firstControl = main.getByRole("searchbox", { name: "Find a task", exact: true });
      assert.equal(
        await firstControl.evaluate((element) => element === document.activeElement),
        true,
        "The first Tab after route navigation must focus Find a task, not a top-bar control"
      );
      assert.equal(await page.getByRole("banner").locator(":focus").count(), 0);

      const skip = page.getByRole("link", { name: "Skip to content" });
      await skip.focus();
      await page.keyboard.press("Enter");
      await focusTarget.waitFor({ state: "attached" });
      assert.equal(await focusTarget.evaluate((element) => globalThis.getComputedStyle(element).outlineStyle), "none");
      await page.keyboard.press("Tab");
      assert.equal(
        await firstControl.evaluate((element) => element === document.activeElement),
        true,
        "The first Tab after Skip to content must focus Find a task, not a top-bar control"
      );
      await firstControl.and(page.locator(":focus-visible")).waitFor();
      assert.equal(await page.getByRole("banner").locator(":focus").count(), 0);
      assert.notEqual(
        await firstControl.evaluate((element) => globalThis.getComputedStyle(element).outlineStyle),
        "none"
      );
    }
  );
}

test("#1993: compact desktop Library keeps filenames and actions on screen", async (t) => {
  const url = await startPreview(t);
  const browser = await openBrowser(t);
  const page = await browser.newPage({ viewport: { width: 900, height: 768 } });
  const name = "synthetic_patient_001_sequencing_batch_002_analysis_rerun_003_read2.sorted.bam";
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "a",
            name: "Sample A",
            files: [{ id: "f", name, kind: "BAM", status: "ready", size_bytes: 100, location: `/fixtures/${name}` }],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.goto(`${url}/next/`);
  const library = page.getByRole("table", { name: "Library", exact: true });
  await library.getByRole("link", { name: "Sample A", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
  await library.getByText("1 BAM", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
  assert.equal(await library.getByText(name, { exact: true }).count(), 0);
  await assertMainFits(page);
  await page.getByText("All files", { exact: true }).click();
  const filename = library.getByText(name, { exact: true });
  await filename.waitFor();
  const filenameFits = await filename.evaluate((element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    const cell = element.closest("td").getBoundingClientRect();
    const lines = [...range.getClientRects()];
    return (
      lines.length > 0 &&
      lines.every((rect) => rect.left >= cell.left && rect.right <= cell.right && rect.bottom <= cell.bottom)
    );
  });
  assert.ok(filenameFits, "The full filename, including its suffix, should fit its cell");
  const view = library.getByRole("button", { name: `Open ${name} in genome viewer`, exact: true });
  await view.waitFor();
  assert.ok(
    await view.evaluate((element) => {
      const { left, right } = element.getBoundingClientRect();
      return left >= 0 && right <= globalThis.innerWidth;
    }),
    "The file action should fit on screen at compact desktop width"
  );
  await assertMainFits(page);
});

test(
  "#1998: tool preflight does not start a job and blocks Start until a successful check",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-tool-jobs"]);
    const description = await fetch(`${url}/v1/ops/reads/realign`);
    assert.equal(description.status, 200);
    assert.ok((await description.json()).params.required.includes("input"));
    const browser = await openBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    const submissions = [];
    page.on("request", (request) => {
      if (request.method() === "POST" && request.url().endsWith("/v1/ops/reads/realign")) {
        submissions.push(request.headers()["x-wgse-job-id"]);
      }
    });
    await page.route(
      "**/v1/estimate",
      (route) =>
        route.fulfill({
          json: {
            ready: false,
            diagnostics: [
              { code: "missing_reference", field: "ref", severity: "error", message: "Reference unavailable." },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          },
        }),
      { times: 1 }
    );
    await page.goto(`${url}/next/tasks`);
    const tasks = page.getByRole("main");
    await tasks.getByRole("link", { name: /^Unsort, unindex or compress/ }).waitFor();
    await page.getByLabel("Find a task").fill("bwa");
    assert.equal(await tasks.getByRole("link", { name: /^Unsort, unindex or compress/ }).count(), 0);
    await tasks.getByRole("link", { name: /^Align to a reference/ }).click();
    await page.waitForURL(/\/next\/task\/align$/);
    const toolOutput = fileURLToPath(new URL("../../../out/w3/", import.meta.url));
    await mkdir(toolOutput, { recursive: true });
    const input = page.getByRole("textbox", { name: /^Input(?: file)?$/i });
    try {
      await input.fill("/example/reads.bam", { timeout: 6000 });
    } catch (error) {
      throw new Error(await page.locator("article").ariaSnapshot(), { cause: error });
    }
    await page.getByText("Reference unavailable.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(await page.getByRole("button", { name: "Start realign" }).isDisabled(), true);
    assert.equal(submissions.length, 0);
    await page.getByRole("button", { name: "Recheck" }).click();
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    await page.getByText("Check details", { exact: true }).click();
    await page.getByText(/GPU: Metal/).waitFor();
    await page.getByRole("main").evaluate((main) => {
      main.scrollTop = 0;
    });
    await page.screenshot({ path: `${toolOutput}/tool-light.png`, animations: "disabled" });
    await page.emulateMedia({ colorScheme: "dark" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await page.screenshot({ path: `${toolOutput}/tool-dark.png`, animations: "disabled" });

    await page.route(
      "**/v1/ops/reads/realign",
      async (route) => {
        assert.ok((await route.fetch()).ok());
        await route.abort();
      },
      { times: 1 }
    );
    await page.getByRole("button", { name: "Start realign" }).click();
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("link", { name: /View job|View result/ })
      .click();
    await page.getByRole("heading", { name: "Realign genome", exact: true }).waitFor();
    assert.equal(submissions.length, 1);
    assert.match(submissions[0], /^[a-f0-9-]{36}$/);
    assert.ok(page.url().endsWith(`/next/jobs/${submissions[0].slice(0, 8)}`));
    const duplicate = await fetch(`${url}/v1/ops/reads/realign`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-wgse-job-id": submissions[0] },
      body: "{}",
    });
    assert.equal(duplicate.status, 409);
  }
);

test(
  "#2062: directory parameters use the allowed folder picker, even for reference data",
  { timeout: 30_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    await page.route("**/v1/browse?*", (route) => {
      const root = new URL(route.request().url()).searchParams.get("root");
      const folder = { root: "fixture", path: "", name: "Allowed", kind: "directory", absolute: "/fixture/allowed" };
      return route.fulfill({
        json: root
          ? {
              folder: folder.absolute,
              entries: [{ ...folder, kind: "BAM", name: "reads.bam", path: "reads.bam" }],
            }
          : { entries: [folder] },
      });
    });
    for (const [slug, op, field, label] of [
      ["batch-file", "workflow/batch", "directory", "Sample folder"],
      ["callability", "health/callability", "ref", "Reference library"],
    ]) {
      await page.route(`**/v1/ops/${op}`, (route) =>
        route.fulfill({
          json: {
            kind: "job",
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op,
            params: {
              properties: {
                [field]: { type: "string", format: "path", "x-ui-label": label, "x-ui-path-kind": "directory" },
              },
              required: [field],
            },
          },
        })
      );
      await page.goto(`${url}${toolTaskHref(slug)}`);
      await page.getByRole("button", { name: `Browse for ${label}`, exact: true }).click();
      const picker = page.getByRole("dialog");
      assert.equal(await picker.getByRole("button", { name: "Installed references" }).count(), 0);
      await picker.getByRole("button", { name: "Allowed", exact: true }).click(); // locator-guard: dynamic — fixture directory name
      await picker.getByRole("button", { name: "Use this folder" }).waitFor();
      assert.equal(await picker.getByRole("button", { name: "reads.bam" }).count(), 0); // locator-guard: dynamic — fixture filename
      await picker.getByRole("button", { name: "Use this folder" }).click();
      assert.equal(await page.getByRole("textbox", { name: label, exact: true }).inputValue(), "/fixture/allowed");
    }
  }
);

test(
  "#2062: auxiliary and reference pickers take a filename without offering unrelated genomes",
  { timeout: 30_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await openBrowser(t)).newPage();
    const folder = { root: "fixture", path: "", name: "Allowed", kind: "directory", absolute: "/fixture/allowed" };
    await page.route("**/v1/browse?*", (route) =>
      route.fulfill({
        json: new URL(route.request().url()).searchParams.has("root")
          ? {
              folder: folder.absolute,
              entries: [
                ["reads.bam", "BAM"],
                ["reads.fq", "FASTQ"],
                ["calls.vcf", "VCF"],
              ].map(([name, kind]) => ({
                ...folder,
                path: name,
                name,
                kind,
                absolute: `${folder.absolute}/${name}`,
              })),
            }
          : { entries: [folder] },
      })
    );
    await page.route("**/api/next/references", (route) =>
      route.fulfill({
        json: {
          status: { genomes: [] },
          listing: { genomes: [] },
        },
      })
    );
    for (const [slug, op, field, label, name] of [
      ["variant-table", "vcf/export", "bed", "BED regions", "panel.bed"],
      ["align", "reads/align", "ref", "Target reference", "custom.fa"],
    ]) {
      const pathField = (label) => ({ type: "string", format: "path", "x-ui-label": label, "x-ui-path-kind": "file" });
      await page.route(`**/v1/ops/${op}`, (route) =>
        route.fulfill({
          json: {
            kind: "job",
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op,
            params: {
              properties: { [field]: pathField(label), ...(field === "ref" ? { r1: pathField("Read 1") } : {}) },
              required: [field],
            },
          },
        })
      );
      await page.goto(`${url}${toolTaskHref(slug)}`);
      const picker = page.getByRole("dialog");
      await page
        .getByRole("button", { name: `${field === "ref" ? "Choose" : "Browse for"} ${label}`, exact: true })
        .click();
      if (field === "ref") await picker.getByRole("button", { name: "Allowed folders" }).click();
      await picker.getByRole("button", { name: "Allowed", exact: true }).click(); // locator-guard: dynamic — fixture directory name
      const filename = picker.getByRole("textbox", { name: "File name" });
      await filename.fill("../outside");
      const useName = picker.getByRole("button", { name: "Use this file name" });
      assert.equal(await useName.isDisabled(), true);
      assert.equal(await picker.getByRole("button", { name: /^(reads|calls)\./ }).count(), 0);
      await filename.fill(name);
      await useName.click();
      assert.equal(
        await page.getByRole("textbox", { name: label, exact: true }).inputValue(),
        `${folder.absolute}/${name}`
      );
    }
    await page.getByRole("button", { name: "Browse for Read 1" }).click();
    const picker = page.getByRole("dialog");
    await picker.getByRole("button", { name: "Allowed", exact: true }).click(); // locator-guard: dynamic — fixture directory name
    await picker.getByRole("button", { name: "reads.fq" }).waitFor(); // locator-guard: dynamic — fixture filename
    assert.equal(await picker.getByRole("button", { name: "calls.vcf" }).count(), 0); // locator-guard: dynamic — fixture filename
    await picker.getByRole("button", { name: "reads.bam" }).click(); // locator-guard: dynamic — fixture filename
    assert.equal(
      await page.getByRole("textbox", { name: "Read 1", exact: true }).inputValue(),
      `${folder.absolute}/reads.bam`
    );
  }
);

test(
  "#2062: selecting a Library VCF clears manually entered imputation reads before preflight",
  { timeout: 30_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await openBrowser(t)).newPage();
    const calls = "/fixture/calls.vcf";
    await page.route("**/v1/library", (route) =>
      route.fulfill({
        json: {
          people: [
            {
              id: "sample",
              name: "Sample",
              files: [
                { id: "calls", name: "calls.vcf", kind: "VCF", location: calls, size_bytes: 4096, status: "ready" },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route("**/v1/ops/call/impute", (route) =>
      route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "call/impute",
          params: {
            "x-ui-input-alternatives": [[["input"], ["vcf_input", "sample"]]],
            properties: {
              input: { type: "string", format: "path", "x-ui-label": "Aligned reads" },
              vcf_input: { type: "string", format: "path", "x-ui-label": "Genotype VCF" },
              sample: { type: "string", "x-ui-label": "Sample name" },
            },
          },
        },
      })
    );
    await page.route("**/v1/estimate", (route) => {
      const { params } = route.request().postDataJSON();
      const ready = Boolean(params.input) !== Boolean(params.vcf_input);
      return route.fulfill({ json: { ready, diagnostics: [], steps: [], uncertainty: [] } });
    });
    await page.goto(`${url}/next/task/impute?tool=impute`);
    const readsInput = page.getByRole("textbox", { name: "Aligned reads" });
    const vcfInput = page.getByRole("textbox", { name: "Genotype VCF" });
    await readsInput.fill("/fixture/manual.bam");
    await page.getByRole("combobox", { name: "Library file" }).selectOption("calls");
    await page.getByRole("button", { name: "Change", exact: true }).click();
    assert.equal(await readsInput.inputValue(), "");
    assert.equal(await vcfInput.inputValue(), calls);
    await page.getByText(/Cleared Aligned reads.*Genotype VCF/).waitFor();
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text

    const sample = page.getByRole("textbox", { name: "Sample name" });
    await sample.fill("Sample");
    await readsInput.fill("/fixture/replacement.cram");
    assert.equal(await vcfInput.inputValue(), "");
    assert.equal(await sample.inputValue(), "");
    await page.getByText(/Cleared .*Genotype VCF.*Sample name.*Aligned reads/).waitFor();
    assert.ok(await page.getByRole("button", { name: "Impute genotypes", exact: true }).isDisabled());
  }
);

test("#2074: switching an exclusive option leaves other groups intact", { timeout: 30_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await (await openBrowser(t)).newPage();
  await page.route("**/v1/ops/lineage/y", (route) =>
    route.fulfill({
      json: {
        kind: "job",
        summary: "Fixture operation",
        certification: "Tested",
        command: "fixture",
        op: "lineage/y",
        params: {
          "x-ui-input-alternatives": [
            [["tree"], ["tree_file"]],
            [["no_ref_inference"], ["assume_reference"]],
          ],
          properties: {
            tree: { type: "string", "x-ui-label": "Named tree" },
            tree_file: { type: "string", format: "path", "x-ui-label": "Tree file" },
            no_ref_inference: { type: "boolean", "x-ui-label": "Use calls only" },
            assume_reference: { type: "boolean", "x-ui-label": "Assume reference" },
          },
        },
      },
    })
  );
  await page.goto(`${url}/next/task/haplogroups?tool=y-haplogroup`);
  const named = page.getByRole("checkbox", { name: "YFull" });
  const tree = page.getByRole("textbox", { name: "Tree file" });
  const callsOnly = page.getByRole("combobox", { name: "Use calls only" });
  await named.check();
  await page.getByText("More options", { exact: true }).click();
  await callsOnly.selectOption("true");
  await tree.fill("/fixture/custom.json");
  assert.equal(await named.isChecked(), false);
  assert.equal(await callsOnly.inputValue(), "true");
  await page.getByRole("combobox", { name: "Assume reference" }).selectOption("true");
  assert.equal(await callsOnly.inputValue(), "");
  assert.equal(await tree.inputValue(), "/fixture/custom.json");
  await page.getByText(/Cleared Use calls only.*Assume reference/).waitFor();
});

test(
  "#2089/#2282: choosing a coverage mode clears the other and uses catalog help instead of raw schema descriptions",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await openBrowser(t)).newPage();
    await page.route("**/v1/ops/qc/coverage", (route) =>
      route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "qc/coverage",
          params: {
            "x-ui-input-alternatives": [[["with_bins"], ["bins"], ["by"]]],
            required: ["input"],
            properties: {
              input: { type: "string", format: "path" },
              with_bins: { type: "boolean", default: false },
              by: { type: "string", format: "path" },
              table_format: {
                type: "string",
                enum: ["tsv", "parquet"],
                description: "File format for saved coverage summaries.",
              },
              status: { type: "boolean", description: "Report whether the existing coverage reports are current." },
            },
          },
        },
      })
    );
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
    );
    await page.goto(`${url}/next/task/check?tool=coverage`);
    await page.getByText(/Choose the format of the depth bands or target table/).waitFor();
    assert.equal(await page.getByText("File format for saved coverage summaries.").count(), 0);
    await page.getByText("All options", { exact: true }).click();
    await page.getByText("Check whether saved depth-band reports are newer than the input.").waitFor();
    assert.equal(await page.getByText("Report whether the existing coverage reports are current.").count(), 0); // locator-guard: dynamic — assert fixture schema help stays hidden
    await page.getByRole("textbox", { name: "Input file" }).fill("/fixture/reads.bam");
    const bands = page.getByRole("checkbox", { name: "Depth bands" });
    const targets = page.getByRole("textbox", { name: "Target regions (BED)" });
    await bands.check();
    await targets.fill("/fixture/targets.bed");
    assert.equal(await bands.isChecked(), false);
    const request = page.waitForRequest(
      (request) => request.url().endsWith("/v1/estimate") && request.postDataJSON().params.with_bins === true
    );
    await bands.check();
    assert.equal(await targets.inputValue(), "");
    const { params } = (await request).postDataJSON();
    assert.equal(params.with_bins, true);
    assert.equal("by" in params, false);
    await assertMainFits(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await assertMainFits(page);
  }
);

test(
  "#2089: arrowing through region choices preserves each draft and sends only the selected scope",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await openBrowser(t)).newPage();
    await page.route("**/v1/ops/reads/extract", (route) =>
      route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "reads/extract",
          params: {
            required: ["input"],
            properties: {
              input: { type: "string", format: "path" },
              region: { type: "string" },
              gene: { type: "string" },
            },
          },
        },
      })
    );
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
    );
    await page.goto(`${url}/next/task/extract`);
    const radio = (name) => page.getByRole("radio", { name, exact: true });
    const input = (name) => page.getByRole("textbox", { name, exact: true });
    await input("Input file").fill("/fixture/reads.bam");
    await input("Region coordinates").fill("chr22:1000-2000");
    await radio("Type it").focus();
    await page.keyboard.press("ArrowLeft");
    await input("Gene symbol").fill("BRCA1");
    await radio("A gene").focus();
    await page.keyboard.press("ArrowLeft");
    await input("Chromosome names").fill("chr22");
    await radio("Chromosomes").focus();
    await page.keyboard.press("ArrowRight");
    assert.equal(await input("Gene symbol").inputValue(), "BRCA1");
    await page.keyboard.press("ArrowRight");
    assert.equal(await input("Region coordinates").inputValue(), "chr22:1000-2000");
    const request = page.waitForRequest(
      (request) => request.url().endsWith("/v1/estimate") && request.postDataJSON().params.region === "chr22"
    );
    await page.keyboard.press("ArrowLeft");
    await page.keyboard.press("ArrowLeft");
    assert.equal(await input("Chromosome names").inputValue(), "chr22");
    const { params } = (await request).postDataJSON();
    assert.equal(params.region, "chr22");
    assert.equal("gene" in params, false);
  }
);

test(
  "#2089: Whole genome omits the saved BED panel until the panel scope is selected again",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await openBrowser(t)).newPage();
    await page.route("**/v1/ops/annotate/chain", (route) =>
      route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "annotate/chain",
          params: {
            properties: {
              vcf_input: { type: "string", format: "path" },
              annotations: { type: "string", default: "clinvar" },
              region: { type: "string" },
              bed: { type: "string", format: "path" },
            },
          },
        },
      })
    );
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
    );
    await page.goto(`${url}/next/task/annotation-chain`);
    await page.getByRole("textbox", { name: "Variant file" }).fill("/fixture/calls.vcf.gz");
    await page.getByText("BED panel", { exact: true }).click();
    const bed = page.getByRole("textbox", { name: "BED panel", exact: true });
    const check = async (edit) => {
      const request = page.waitForRequest(
        (request) => request.url().endsWith("/v1/estimate") && request.method() === "POST"
      );
      await edit();
      const { params } = (await request).postDataJSON();
      // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
      await page
        .getByRole("region", { name: "Tool actions" })
        .getByRole("status")
        .filter({ hasText: /^Ready$/ })
        .waitFor();
      assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
      return params;
    };
    assert.equal((await check(() => bed.fill("/fixture/targets.bed"))).bed, "/fixture/targets.bed");
    const whole = await check(() => page.getByText("Whole genome", { exact: true }).click());
    assert.equal(await bed.count(), 0);
    assert.equal("bed" in whole || "region" in whole, false);
    await page.getByText("BED panel", { exact: true }).click();
    assert.equal(await bed.inputValue(), "/fixture/targets.bed");
  }
);

test("#2089: VEP finds the installed CHM13 cache from a Library file labelled t2t", { timeout: 30_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await (await openBrowser(t)).newPage();
  await page.route("**/v1/library", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "sample",
            name: "Example Sample",
            files: [
              {
                id: "chm13",
                name: "chm13.vcf.gz",
                kind: "VCF",
                build: "t2t",
                location: "/fixture/chm13.vcf.gz",
                size_bytes: 4096,
                status: "ready",
              },
            ],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/v1/ops/annotate/vep", (route) =>
    route.fulfill({
      json: {
        kind: "job",
        summary: "Fixture operation",
        certification: "Tested",
        command: "fixture",
        op: "annotate/vep",
        params: {
          properties: { input: { type: "string", format: "path" } },
        },
      },
    })
  );
  await page.route("**/api/next/references", (route) =>
    route.fulfill({
      json: {
        status: { vepCache: { engine: "vep-rs", versions: ["116_GRCh38", "116_T2T-CHM13v2.0"] } },
      },
    })
  );
  await page.goto(`${url}/next/task/annotate?tool=vep`);
  await page.getByRole("combobox", { name: "Library file" }).selectOption("chm13");
  const readiness = page.getByRole("region", { name: "Reference data" });
  await readiness.getByText("116_T2T-CHM13v2.0", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived reference label
  assert.equal(await readiness.getByText(/No matching cache|116_GRCh38/).count(), 0);
});

test(
  "#2089: a restricted region invalidates the previous check and cannot run empty",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await openBrowser(t)).newPage();
    const button = (name) => page.getByRole("button", { name, exact: true });
    for (const [op, parameters] of [
      ["call/small", { input: { type: "string", format: "path" }, region: { type: "string" } }],
      [
        "reads/extract",
        { input: { type: "string", format: "path" }, region: { type: "string" }, gene: { type: "string" } },
      ],
    ]) {
      await page.route(`**/v1/ops/${op}`, (route) =>
        route.fulfill({
          json: {
            kind: "job",
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op,
            params: {
              required: ["input"],
              properties: parameters,
            },
          },
        })
      );
    }
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
    );
    await page.goto(`${url}/next/task/variants?tool=deepvariant`);
    await page.getByRole("textbox", { name: "Input file" }).fill("/fixture/reads.bam");
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    assert.equal(await button("Start DeepVariant").isEnabled(), true);
    await page.getByRole("radio", { name: "Whole genome" }).focus();
    await page.keyboard.press("ArrowRight");
    assert.equal(await page.getByRole("radio", { name: "Chromosomes" }).isChecked(), true);
    assert.equal(await button("Start DeepVariant").isDisabled(), true);
    await page.getByText("Enter at least one chromosome.").waitFor();
    await page.getByRole("textbox", { name: "Chromosome names" }).fill("chr22");
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    await page.getByText("Type it", { exact: true }).click();
    assert.equal(await button("Start DeepVariant").isDisabled(), true);

    await page.goto(`${url}/next/task/extract`);
    await page.getByText("A gene", { exact: true }).click();
    assert.equal(await page.getByRole("radio", { name: "Whole genome" }).count(), 0);
    await button("Check inputs").click();
    await page.getByText("Enter a gene symbol.").first().waitFor();
  }
);

test(
  "#2089: GTEx stays last and a dry run still lets the user start the real chain",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await openBrowser(t)).newPage();
    const button = (name) => page.getByRole("button", { name, exact: true });
    const op = "annotate/chain";
    await page.route(`**/v1/ops/${op}`, (route) =>
      route.request().method() === "GET"
        ? route.fulfill({
            json: {
              kind: "job",
              summary: "Fixture operation",
              certification: "Tested",
              command: "fixture",
              op,
              params: {
                properties: {
                  vcf_input: { type: "string", format: "path" },
                  annotations: { type: "string", default: "clinvar,revel" },
                  dry_run: { type: "boolean", default: false },
                },
              },
            },
          })
        : route.fulfill({ json: { id: route.request().postDataJSON().dry_run ? "dry-fixture" : "run-fixture" } })
    );
    await page.route(/\/v1\/jobs\/(?!events(?:\?|$))[^/]+$/, (route) =>
      route.fulfill({
        json: {
          id: new URL(route.request().url()).pathname.split("/").at(-1),
          op,
          status: "succeeded",
        },
      })
    );
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
    );
    await page.goto(`${url}/next/task/annotation-chain`);
    await page.getByRole("textbox", { name: "Variant file" }).fill("/fixture/calls.vcf.gz");
    await page.getByRole("checkbox", { name: /Export GTEx associations last/ }).check();
    await button("Move REVEL earlier").click();
    assert.equal(await page.getByRole("button", { name: /Move GTEx/ }).count(), 0);
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    const submission = () =>
      page.waitForRequest((request) => request.url().endsWith(`/v1/ops/${op}`) && request.method() === "POST");
    const dryRun = submission();
    await button("Dry run").click();
    const dryParams = (await dryRun).postDataJSON();
    assert.equal(dryParams.dry_run, true);
    assert.equal(dryParams.annotations, "revel,clinvar,gtex");
    await page.getByRole("link", { name: "View dry run" }).waitFor();
    assert.equal(await button("Recheck").isEnabled(), true);
    const realRun = submission();
    await button("Run chain").click();
    assert.notEqual((await realRun).postDataJSON().dry_run, true);
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("link", { name: "View result", exact: true })
      .waitFor();
  }
);

test(
  "#2089: a joint trio VCF keeps all three explicit roles and requires distinct sample names",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await openBrowser(t)).newPage();
    const vcf = "/fixture/family.vcf.gz";
    const file = { type: "string", format: "path" };
    await page.route("**/v1/library", (route) =>
      route.fulfill({
        json: {
          people: [
            {
              id: "family",
              name: "Family",
              files: [
                { id: "joint", name: "family.vcf.gz", kind: "VCF", location: vcf, size_bytes: 4096, status: "ready" },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route("**/v1/ops/vcf/trio", (route) =>
      route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "vcf/trio",
          params: {
            properties: {
              proband: file,
              mother: file,
              father: file,
              proband_sample: { type: "string" },
              mother_sample: { type: "string" },
              father_sample: { type: "string" },
            },
          },
        },
      })
    );
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
    );
    await page.goto(`${url}/next/task/trio`);
    await page.getByRole("combobox", { name: "Child", exact: true }).selectOption("joint");
    await page.getByRole("button", { name: "Use child’s VCF for all three" }).click();
    assert.equal(await page.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "joint");
    assert.equal(await page.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "joint");
    const check = page.getByRole("button", { name: "Check inputs", exact: true });
    await check.click();
    await page.getByText(/Enter the mother’s name as it appears/).waitFor();
    for (const [role, name] of [
      ["Child", "young"],
      ["Mother", "adult-a"],
      ["Father", "young"],
    ])
      await page.getByRole("textbox", { name: `${role}’s VCF sample` }).fill(name);
    await check.click();
    await page.getByText("Choose a different VCF sample for each role.").first().waitFor();
    const request = page.waitForRequest(
      (request) => request.url().endsWith("/v1/estimate") && request.method() === "POST"
    );
    await page.getByRole("textbox", { name: "Father’s VCF sample" }).fill("adult-b");
    const { params } = (await request).postDataJSON();
    assert.deepEqual([params.proband, params.mother, params.father], [vcf, vcf, vcf]);
    assert.deepEqual(
      [params.proband_sample, params.mother_sample, params.father_sample],
      ["young", "adult-a", "adult-b"]
    );
  }
);

const fileCleanups = [];
const fileAbort = new AbortController();
let sharedRealEditsHarnessPromise;
let activeRealEditsState = null;

after(async () => {
  fileAbort.abort();
  if (sharedRealEditsHarnessPromise) {
    await sharedRealEditsHarnessPromise.catch(() => undefined);
  }
  const errors = [];
  for (const cleanup of fileCleanups.splice(0).reverse()) {
    try {
      await cleanup();
    } catch (error) {
      errors.push(error);
    }
  }
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Shared real-edits test harness cleanup failed");
});

function createRealFixtureState({
  withResult = false,
  batch = false,
  overlapping = false,
  assignable = false,
  paired = false,
  mateNames = ["reads_R1_001.fastq.gz", "reads_R2_001.fastq.gz"],
} = {}) {
  const people = [
    {
      id: personId,
      name: "Example Sample",
      files: [{ id: fileId, name: "fixture.cram", kind: "CRAM", size_bytes: 2e9, status: "ready" }],
    },
  ];
  const unassigned = [];
  if (withResult) {
    const resultId = "e".repeat(64);
    people[0].folder = "people/example-sample";
    people[0].relationship = "son";
    Object.assign(people[0].files[0], {
      readiness: { index: "present", coordinate_sorted: true },
      build: "hg38",
      ref: "hs38",
      depth: 30,
      depth_estimated: true,
      result_ids: [resultId],
      folder: "cram",
    });
    unassigned.push(
      {
        id: resultId,
        name: "calls.vcf.gz",
        kind: "VCF",
        size_bytes: 4096,
        status: "ready",
        source_ids: [fileId],
        sources_complete: true,
        person_sources_complete: true,
        readiness: { index: "missing" },
      },
      {
        id: "c".repeat(64),
        name: "dna-test.txt",
        kind: "RAW",
        size_bytes: 123,
        status: "ready",
        source_ids: [fileId],
        sources_complete: true,
        person_sources_complete: true,
        job: "export-fixture",
      }
    );
  }
  const unlisted = [];
  let generation = 1;
  const version = () => String(generation).padStart(64, "0");
  const directory = { root: "root1", path: "", name: "Fixture folder", kind: "directory" };
  const candidate = { ...directory, path: "new.vcf", name: "new.vcf", kind: "VCF", file_version: "d".repeat(64) };
  const nested = { ...directory, path: "nested", name: "Nested folder" };
  const nestedRoot = { ...nested, path: "", root: "root2" };
  const blockCalls = {
    ...candidate,
    root: nestedRoot.root,
    path: "blocks.g.vcf",
    name: "blocks.g.vcf",
    kind: "gVCF",
    file_version: "9".repeat(64),
  };
  const mates = paired
    ? mateNames.map((name, index) => ({
        ...directory,
        name,
        path: name,
        kind: "FASTQ",
        file_version: String(index + 1).repeat(64),
      }))
    : [];
  const files = batch
    ? [
        candidate,
        { ...candidate, path: "more.vcf", name: "more.vcf", file_version: "e".repeat(64) },
        { ...candidate, path: "skip.fq", name: "skip.fq", kind: "FASTQ", file_version: "f".repeat(64) },
      ]
    : [candidate, ...mates];
  if (assignable || paired) {
    people.push({ id: "c".repeat(32), name: "Bob", files: [] });
    for (const { name, kind, ...selection } of paired ? mates : [candidate]) {
      unassigned.push({
        id: selection.file_version,
        name,
        kind,
        size_bytes: 123,
        status: "ready",
        selection,
        person_sources_complete: false,
      });
    }
  }
  const withLocation = (file) => ({
    ...file,
    location: file.id === fileId ? fixtureLocation : `/fixture/sample/${file.name}`,
  });
  const disk = { id: "d1", name: "Fixture disk", free_bytes: 3e9, reserved_bytes: 1e9, known_reserved_bytes: 1e9 };
  let diskReads = 0;
  return {
    people,
    unassigned,
    unlisted,
    disk,
    directory,
    candidate,
    nested,
    nestedRoot,
    blockCalls,
    files,
    overlapping,
    withLocation,
    version,
    nextGeneration: () => ++generation,
    recordDiskRead: () => {
      diskReads += 1;
    },
    getDiskReads: () => diskReads,
  };
}

async function handleRealFixtureRequest(state, token, request, response) {
  const {
    people,
    unassigned,
    unlisted,
    disk,
    directory,
    candidate,
    nested,
    nestedRoot,
    blockCalls,
    files,
    overlapping,
    withLocation,
    version,
    nextGeneration,
    recordDiskRead,
  } = state;
  if (request.headers.authorization !== `Bearer ${token}`) {
    response.writeHead(401).end();
    return;
  }
  if (request.url === "/v1/jobs/example/events") {
    response
      .writeHead(200, { "Content-Type": "text/event-stream" })
      .end('event: status\ndata: {"status":"succeeded"}\n\n');
    return;
  }
  if (request.url === "/v1/disks") recordDiskRead();
  let body = {
    "/v1/": { name: "wgsextract", version: "fixture" },
    "/v1/library": { people, unassigned, unlisted: [], version: version(), truncated: false },
    "/v1/library?include_unlisted=1": {
      people: people.map((person) => ({ ...person, files: person.files.map(withLocation) })),
      unassigned: unassigned.map(withLocation),
      unlisted: unlisted.map(withLocation),
      version: version(),
      truncated: false,
    },
    "/v1/disks": { disks: [disk] },
    "/v1/browse": { entries: overlapping ? [directory, nestedRoot] : [directory], truncated: false },
    "/v1/browse?root=root1&path=": { entries: overlapping ? [nested] : files, truncated: false },
    "/v1/browse?root=root1&path=nested": { entries: [{ ...candidate, path: "nested/new.vcf" }], truncated: false },
    "/v1/browse?root=root2&path=": {
      entries: [{ ...candidate, root: nestedRoot.root }, blockCalls],
      truncated: false,
    },
  }[request.url];
  if (request.method === "POST" && request.url !== "/v1/library/suggest") {
    let payload = "";
    for await (const chunk of request) payload += chunk;
    const data = JSON.parse(payload);
    if (data.version !== version()) {
      response.writeHead(409, { "Content-Type": "application/json" }).end('{"error":{"code":"library_changed"}}');
      return;
    }
    const generation = nextGeneration();
    body = { version: version() };
    if (request.url === "/v1/library/register") {
      const selected = files.find(
        (file) => file.path === data.path && file.root === data.root && file.file_version === data.file_version
      );
      const person =
        people.find(({ id }) => id === data.person_id) ??
        (data.name ? { id: generation.toString(16).padStart(32, "f"), name: data.name, files: [] } : undefined);
      if (!selected || !person) {
        response.writeHead(400).end();
        return;
      }
      if (!people.includes(person)) people.push(person);
      const id = selected.file_version;
      const unassignedIndex = unassigned.findIndex((file) => file.id === id);
      const assigned = unassignedIndex >= 0 ? unassigned.splice(unassignedIndex, 1)[0] : undefined;
      person.files.push(
        assigned
          ? { ...assigned, selection: undefined }
          : { id, name: selected.name, kind: selected.kind, size_bytes: 123, status: "ready" }
      );
      body = { person_id: person.id, file_id: id, version: version() };
    } else if (request.url === `/v1/library/people/${personId}`) {
      Object.assign(people[0], { name: data.name, note: data.note, relationship: data.relationship });
    } else if (data.confirmed && request.url === `/v1/library/people/${personId}/remove`) {
      unassigned.push(...people.pop().files);
    } else if (data.confirmed && request.url === `/v1/library/files/${fileId}/visibility`) {
      const from = data.listed ? unlisted : (people[0]?.files ?? unassigned);
      const to = data.listed ? (people[0]?.files ?? unassigned) : unlisted;
      to.push(from.pop());
    } else {
      response.writeHead(400).end();
      return;
    }
  }
  if (request.method === "POST" && request.url === "/v1/library/suggest") {
    let payload = "";
    for await (const chunk of request) payload += chunk;
    const { root, path } = JSON.parse(payload);
    if (root !== candidate.root || path !== candidate.path) {
      response.writeHead(400).end();
      return;
    }
    body = {
      status: "match",
      reason: null,
      compared: 1,
      incomplete: false,
      matches: [
        {
          person_id: people[0].id,
          confidence: "strong_similarity",
          shared_sites: 875,
          chromosomes: 12,
          relatedness: 0.99,
          opposing_genotypes: 2,
        },
      ],
    };
  }
  if (request.method === "DELETE" && request.url.startsWith("/v1/library/suggest?id=")) {
    body = { ok: true };
  }
  if (!body) {
    response.writeHead(500).end();
    return;
  }
  response.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(body));
}

async function ensureSharedRealEditsHarness() {
  if (fileAbort.signal.aborted) throw new Error("Shared real-edits test harness teardown in progress");
  if (!sharedRealEditsHarnessPromise) {
    sharedRealEditsHarnessPromise = (async () => {
      const token = randomBytes(32).toString("hex");
      const fake = createHttpServer((request, response) => {
        if (!activeRealEditsState) {
          response.writeHead(503).end();
          return;
        }
        void handleRealFixtureRequest(activeRealEditsState, token, request, response);
      });
      fake.listen(0, "127.0.0.1");
      await once(fake, "listening");
      fileCleanups.push(
        () =>
          new Promise((resolve) => {
            fake.closeAllConnections?.();
            fake.close(resolve);
          })
      );
      const privateDir = `${output}real-shared-${randomBytes(8).toString("hex")}`;
      await mkdir(privateDir, { recursive: true, mode: 0o700 });
      fileCleanups.push(() => rm(privateDir, { recursive: true, force: true }));
      const discovery = `${privateDir}/server.json`;
      await writeFile(
        discovery,
        JSON.stringify({
          url: `http://127.0.0.1:${fake.address().port}/v1`,
          pid: process.pid,
          token,
        }),
        { mode: 0o600 }
      );
      activeRealEditsState = createRealFixtureState();
      const fileScope = {
        signal: fileAbort.signal,
        after: (fn) => fileCleanups.push(fn),
      };
      try {
        const url = await startPreview(
          fileScope,
          ["--api", "real", "--server-json", discovery, "--library-edits"],
          {},
          { reuse: false }
        );
        return { url };
      } finally {
        activeRealEditsState = null;
      }
    })();
  }
  return sharedRealEditsHarnessPromise;
}

async function sharedRealEditsPreview(t, options = {}) {
  const { url } = await ensureSharedRealEditsHarness();
  const state = createRealFixtureState(options);
  activeRealEditsState = state;
  t.after(() => {
    if (activeRealEditsState === state) activeRealEditsState = null;
  });
  return { url, disk: state.disk, people: state.people };
}

async function realFixture(t, options = {}) {
  const token = randomBytes(32).toString("hex");
  const password = randomBytes(32).toString("hex");
  const state = createRealFixtureState(options);
  const fake = createHttpServer((request, response) => void handleRealFixtureRequest(state, token, request, response));
  fake.listen(0, "127.0.0.1");
  await once(fake, "listening");
  t.after(() => fake.close());
  const privateDir = `${output}real-${randomBytes(8).toString("hex")}`;
  await mkdir(privateDir, { recursive: true, mode: 0o700 });
  t.after(() => rm(privateDir, { recursive: true, force: true }));
  const discovery = `${privateDir}/server.json`;
  const review = `${privateDir}/review.txt`;
  await writeFile(
    discovery,
    JSON.stringify({
      url: `http://127.0.0.1:${fake.address().port}/v1`,
      pid: process.pid,
      token,
    }),
    { mode: 0o600 }
  );
  await writeFile(review, password, { mode: 0o600 });
  return {
    token,
    password,
    discovery,
    review,
    disk: state.disk,
    people: state.people,
    getDiskReads: state.getDiskReads,
  };
}

test(
  "Real preview authorizes LAN review without exposing the CLI bearer or mutating jobs",
  { timeout: 45_000 },
  async (t) => {
    const { token, password, discovery, review, disk, people, getDiskReads } = await realFixture(t);
    const credentials = { authorization: `Basic ${Buffer.from(`review:${password}`).toString("base64")}` };
    const url = await startPreview(
      t,
      ["--api", "real", "--server-json", discovery, "--host", "0.0.0.0", "--review-password-file", review],
      credentials
    );

    assert.equal((await fetch(`${url}/next/`)).status, 401);
    assert.equal((await fetch(`${url}/v1/library`)).status, 401);
    assert.equal(
      (
        await fetch(`${url}/v1/library`, {
          headers: { ...credentials, origin: "http://untrusted.invalid" },
        })
      ).status,
      403
    );
    for (const [path, method] of [
      ["library", "POST"],
      ["library/register", "POST"],
      ["library/suggest", "POST"],
      ["library?include_unlisted=1", "GET"],
      [`library/people/${personId}`, "POST"],
      [`library/people/${personId}/remove`, "POST"],
      [`library/files/${fileId}/visibility`, "POST"],
      ["browse", "GET"],
      ["ops", "GET"],
      ["jobs/example", "DELETE"],
    ]) {
      assert.equal((await fetch(`${url}/v1/${path}`, { method, headers: credentials })).status, 404);
    }
    const events = await fetch(`${url}/v1/jobs/example/events`, { headers: credentials });
    assert.match(await events.text(), /succeeded/);

    const browser = await openBrowser(t);
    const page = await browser.newPage({ httpCredentials: { username: "review", password } });
    await page.clock.install();
    const exposed = [];
    page.on("request", (request) => {
      if (JSON.stringify(request.headers()).includes(token)) exposed.push(request.url());
    });
    const document = await page.goto(`${url}/next/`);
    assert.ok(!(await document.text()).includes(token));
    await page.getByRole("table", { name: "Library", exact: true }).getByText("1 CRAM", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    // #2907 B2: the legend owns the total; the footer retains free space and job budgets.
    await page.getByText("Total 2 GB", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture total
    assert.equal(await page.getByText("2 GB of genome files", { exact: true }).count(), 0); // locator-guard: dynamic — removed fixture total
    await page.getByText("3 GB free on Fixture disk · 1 GB budgeted for running jobs", { exact: true }).waitFor(); // locator-guard: dynamic — composed fixture disk measurements
    disk.free_bytes = 2e9;
    disk.reserved_bytes = null;
    await advancePoll(page, getDiskReads, `${url}/v1/disks`, 5_000);
    await page
      .getByText("2 GB free on Fixture disk · 1 GB budgeted, with other estimates unavailable", { exact: true }) // locator-guard: dynamic — composed fixture disk measurements
      .waitFor();
    await page.goto(`${url}${personPage}`);
    await page.getByRole("heading", { name: "Example Sample" }).waitFor();
    await page.getByRole("listitem").getByText("fixture.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    await page.getByRole("listitem").getByText("2 GB", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    assert.equal(await page.getByRole("button", { name: "Person settings", exact: true }).count(), 0);
    people.length = 0;
    await page.goto(`${url}/next/`);
    await page.reload();
    await page.getByRole("heading", { name: "Add your first genome" }).waitFor();
    await page.getByRole("list", { name: "Disk space" }).getByText("1 GB budgeted", { exact: false }).waitFor();
    assert.ok(await page.getByRole("button", { name: "Add files" }).isDisabled());
    assert.deepEqual(exposed, []);
  }
);

test(
  "Add files browses behind the loopback opt-in and returns to the selected person (#2004)",
  { timeout: 45_000 },
  async (t) => {
    const { url } = await sharedRealEditsPreview(t);
    const post = { method: "POST", headers: { "content-type": "application/json" }, body: "{}" };
    assert.equal((await fetch(`${url}/v1/library/register`, post)).status, 404);
    assert.equal(
      (
        await fetch(`${url}/v1/library/register`, {
          ...post,
          headers: { ...post.headers, origin: "http://untrusted.invalid" },
        })
      ).status,
      403
    );

    const browser = await openBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    await page.goto(`${url}${personPage}`);
    await page.getByRole("heading", { name: "Example Sample" }).waitFor();
    await page.route("**/v1/browse", (route) => route.abort(), { times: 1 });
    await page.getByRole("link", { name: "Add a file for Example Sample" }).click();
    await page.getByRole("button", { name: "Choose files", exact: true }).click();
    await page.getByRole("alert").waitFor();
    await page.getByRole("button", { name: "Try again" }).click();
    await page.getByRole("button", { name: "Fixture folder" }).click(); // locator-guard: dynamic — fixture directory name
    await page.getByRole("button", { name: "new.vcf" }).click(); // locator-guard: dynamic — fixture filename
    await page.getByRole("button", { name: "Review files" }).click();
    await page.waitForFunction(() => document.activeElement?.textContent === "Found 1 item");
    assert.equal(await page.getByLabel("Whose is it?").inputValue(), personId);
    await page.getByLabel("Whose is it?").selectOption("");
    await page.route(
      "**/v1/library/suggest",
      async (route) => {
        await route.abort().catch(() => {});
      },
      { times: 1 }
    );
    await page.getByRole("button", { name: "Compare genotypes" }).click();
    await page.getByText("Couldn’t compare files.", { exact: false }).waitFor();
    const pending = page.waitForRequest(
      (request) => request.method() === "POST" && request.url().endsWith("/library/suggest")
    );
    const hold = Promise.withResolvers();
    const routeFinished = Promise.withResolvers();
    t.after(() => hold.resolve());
    await page.route(
      "**/v1/library/suggest",
      async (route) => {
        await hold.promise;
        await route.abort().catch(() => {});
        routeFinished.resolve();
      },
      { times: 1 }
    );
    await page.getByRole("button", { name: "Compare genotypes" }).click();
    const posted = await pending;
    const cancelled = page.waitForResponse(
      (response) =>
        response.request().method() === "DELETE" &&
        new URL(response.url()).searchParams.get("id") === posted.postDataJSON().id
    );
    await page.getByRole("button", { name: "Cancel comparison" }).click();
    assert.equal((await cancelled).status(), 200);
    await page.getByText("Comparison cancelled.", { exact: false }).waitFor();
    hold.resolve();
    await routeFinished.promise;
    await page.getByRole("button", { name: "Compare genotypes" }).click();
    await page.getByText("875 shared sites", { exact: false }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    assert.equal(await page.getByLabel("Whose is it?").inputValue(), "");
    const choice = page.getByRole("button", { name: "Choose Example Sample" });
    await choice.click();
    assert.equal(await page.getByLabel("Whose is it?").inputValue(), personId);
    await page.getByText("Add the file to confirm.", { exact: false }).waitFor();
    await mkdir(editOutput, { recursive: true });
    await page.screenshot({ path: `${editOutput}/add-light.png`, animations: "disabled" });
    await mkdir(suggestionsOutput, { recursive: true });
    await page.screenshot({ path: `${suggestionsOutput}/suggestion-light.png`, animations: "disabled" });
    await page.emulateMedia({ colorScheme: "dark" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await page.screenshot({ path: `${editOutput}/add-dark.png`, animations: "disabled" });
    await page.screenshot({ path: `${suggestionsOutput}/suggestion-dark.png`, animations: "disabled" });
    await page.setViewportSize({ width: 390, height: 844 });
    await assertMainFits(page);
    await page.getByRole("button", { name: "Add file", exact: true }).click();
    await page.getByRole("link", { name: "Open Example Sample" }).click();
    await page.getByRole("heading", { name: "Example Sample" }).waitFor();
    await page.getByRole("listitem").getByText("new.vcf", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  }
);

test("#1992: Add keeps saved files visible when the next registration is stale", { timeout: 45_000 }, async (t) => {
  const { url } = await sharedRealEditsPreview(t, { batch: true });
  const browser = await openBrowser(t);
  const page = await browser.newPage();
  await page.goto(`${url}/next/`);
  await page.locator("main").getByRole("link", { name: "Add files" }).click();
  await page.getByRole("button", { name: "Choose a folder", exact: true }).click();
  await page.getByRole("button", { name: "Fixture folder" }).click(); // locator-guard: dynamic — fixture directory name
  await page.getByRole("button", { name: "Select files in this folder" }).click();
  await page.getByRole("button", { name: "Review files" }).click();
  // #2907 B4: folder review keeps Change selection and the distinct file picker.
  assert.equal(await page.getByRole("button", { name: "Choose a folder", exact: true }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "Choose files", exact: true }).count(), 1);
  assert.equal(await page.getByRole("button", { name: "Change selection", exact: true }).count(), 1);
  const row = (name) => page.getByRole("listitem").filter({ hasText: name });
  await row("new.vcf").getByLabel("Whose is it?").selectOption(personId);
  await row("more.vcf").getByLabel("Name of the new person").fill("Example New");
  await row("skip.fq").getByLabel("Whose is it?").selectOption({ label: "Skip this file" });
  await page.route("**/v1/library/register", async (route) => {
    if (route.request().postDataJSON().path === "more.vcf") {
      await route.fulfill({ status: 409, json: { error: { code: "library_changed" } } });
    } else await route.continue();
  });
  await page.getByRole("button", { name: "Add 2 files" }).click();
  await page.getByRole("alert").filter({ hasText: "The library changed" }).waitFor();
  await row("new.vcf").getByRole("link", { name: "Open Example Sample" }).waitFor();
  await page.getByText("1 added · 1 to add · 1 skipped").waitFor();
  assert.ok(await page.getByRole("button", { name: "Add file", exact: true }).isDisabled());
  await page.unroute("**/v1/library/register");
  await page.getByRole("button", { name: "Refresh library" }).click();
  assert.equal(await row("more.vcf").getByLabel("Name of the new person").inputValue(), "Example New");
  await page.getByRole("button", { name: "Add file", exact: true }).click();
  await row("more.vcf").getByRole("link", { name: "Open Example New" }).click();
  await page.getByRole("heading", { name: "Example New" }).waitFor(); // locator-guard: dynamic — fixture person name
  assert.equal(await page.getByRole("row").filter({ hasText: "skip.fq" }).count(), 0);
});

test("#2051: Add counts overlapping roots once and does not offer gVCF comparison", { timeout: 45_000 }, async (t) => {
  const { url } = await sharedRealEditsPreview(t, { overlapping: true });
  const browser = await openBrowser(t);
  const page = await browser.newPage();
  await page.goto(`${url}/next/`);
  const button = (name) => page.getByRole("button", { name });
  await page.locator("main").getByRole("link", { name: "Add files" }).click();
  await button("Choose files").click();
  await button("Fixture folder").click();
  await button("Nested folder").click();
  await button("new.vcf").click();
  await button("Up one folder").click();
  await button("Up one folder").click();
  await page.getByRole("heading", { name: "Allowed folders" }).waitFor();
  await button("Nested folder").click();
  assert.equal(await button("new.vcf").getAttribute("aria-pressed"), "true");
  await button("new.vcf").click();
  assert.equal(await button("new.vcf").getAttribute("aria-pressed"), "false");
  await button("new.vcf").click();
  await button("Select files in this folder").click();
  await button("Review files").click();
  const review = page.getByRole("region", { name: "Review files" });
  // #2907 B4: the contextual change action replaces only the matching picker action.
  assert.equal(await page.getByRole("button", { name: "Choose files", exact: true }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "Choose a folder", exact: true }).count(), 1);
  await page.getByRole("button", { name: "Change selection", exact: true }).click();
  await page.getByRole("button", { name: "Review files", exact: true }).click();
  assert.equal(await review.getByRole("listitem").count(), 2);
  assert.equal(await review.getByRole("listitem").filter({ hasText: "new.vcf" }).count(), 1);
  const gvcf = review.getByRole("listitem").filter({ hasText: "blocks.g.vcf" });
  await gvcf.getByText("Comparison is available for small single-sample VCFs", { exact: false }).waitFor();
  assert.equal(await gvcf.getByRole("button", { name: "Compare genotypes" }).count(), 0);
});

async function expectOwnershipProblem(form, reason) {
  const alert = form.getByRole("alert");
  await alert.waitFor();
  assert.match(await alert.innerText(), reason);
  assert.match(await alert.innerText(), /Original\/genome-config\.toml/);
  assert.equal(await form.getByRole("button", { name: "Refresh library" }).count(), 0);
}

test("#3029: Move file offers the displayed owner only for conflicting catalog claims", async (t) => {
  const { url, people } = await sharedRealEditsPreview(t, { assignable: true });
  const page = await (await openBrowser(t)).newPage();
  for (const conflict of [false, true]) {
    people[0].files[0].ownership_conflict = conflict;
    await page.goto(`${url}${personPage}`);
    await page.getByLabel("Actions for fixture.cram").click();
    await page.getByRole("button", { name: "Move to another person…" }).click();
    const dialog = page.getByRole("dialog");
    const target = dialog.getByRole("combobox");
    await target.waitFor();
    const options = await target.locator("option").allTextContents();
    assert.ok(options.includes("Bob"), `Missing other person in ${options}`);
    assert.equal(options.includes(people[0].name), conflict, `Move targets: ${options}`);
    if (!conflict) continue;
    await target.selectOption(personId);
    const request = page.waitForRequest(`**/v1/library/files/${fileId}/person`);
    await dialog.getByRole("button", { name: "Move file", exact: true }).click();
    assert.equal((await request).postDataJSON().person_id, personId);
  }
});

test("#3029: Move file offers the displayed owner when the list may omit another claim", async (t) => {
  const { url, people } = await sharedRealEditsPreview(t, { assignable: true });
  const page = await (await openBrowser(t)).newPage();
  await page.route("**/v1/library?include_unlisted=1", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), truncated: true } });
  });
  await page.goto(`${url}${personPage}`);
  await page.getByLabel("Actions for fixture.cram").click();
  await page.getByRole("button", { name: "Move to another person…" }).click();
  const target = page.getByRole("dialog").getByRole("combobox");
  await target.waitFor();
  const options = await target.locator("option").allTextContents();
  assert.ok(options.includes(people[0].name), `Truncated move targets: ${options}`);
  await target.selectOption(personId);
  assert.equal(await target.inputValue(), personId);
});

test("#3181: failed catalog recovery names affected paths and replaces Save with Refresh", async (t) => {
  const { url } = await sharedRealEditsPreview(t);
  const page = await (await openBrowser(t)).newPage();
  const path = "Original/genome-config.toml; Other/genome-config.toml";
  await page.route(`**/v1/library/people/${personId}`, (route) =>
    route.fulfill({ status: 500, json: { error: { code: "catalog_restore_failed", reason: "restore_failed", path } } })
  );
  await page.goto(`${url}${personPage}`);
  await choosePersonAction(page, "Edit name and details…");
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Note").fill("Edited note");
  const save = dialog.getByRole("button", { name: "Done", exact: true });
  await save.click();
  const alert = await dialog.getByRole("alert").innerText();
  assert.ok(alert.includes(path), alert);
  assert.match(alert, /refresh the library and check/i);
  assert.doesNotMatch(alert, /try again/i);
  assert.equal(await save.count(), 0);
  await dialog.getByRole("button", { name: "Refresh library" }).click();
  await dialog.waitFor({ state: "hidden" });
});

test("#2998: Move file names unrestored catalogs and offers a refresh", async (t) => {
  const { url } = await sharedRealEditsPreview(t, { assignable: true });
  const page = await (await openBrowser(t)).newPage();
  await page.route(`**/v1/library/files/${fileId}/person`, (route) =>
    route.fulfill({
      status: 500,
      json: {
        error: { code: "ownership_restore_failed", reason: "restore_failed", path: "Original/genome-config.toml" },
      },
    })
  );
  await page.goto(`${url}${personPage}`);
  await page.getByLabel("Actions for fixture.cram").click();
  await page.getByRole("button", { name: "Move to another person…" }).click();
  await page.getByRole("button", { name: "Move file", exact: true }).click();
  const dialog = page.getByRole("dialog");
  assert.match(await dialog.getByRole("alert").innerText(), /Original\/genome-config\.toml.*move the file again/i);
  await dialog.getByRole("button", { name: "Refresh library" }).waitFor();
});

test("#2998: Add file identifies the online-only catalog blocking assignment", async (t) => {
  const { url } = await sharedRealEditsPreview(t, { assignable: true });
  const page = await (await openBrowser(t)).newPage();
  await page.route("**/v1/library/register", (route) =>
    route.fulfill({
      status: 409,
      json: { error: { code: "library_truncated", reason: "online_only", path: "Original/genome-config.toml" } },
    })
  );
  await page.goto(`${url}/next/`);
  await page.getByRole("link", { name: "Choose a person", exact: true }).click();
  await page.getByLabel("Whose is it?").selectOption({ label: "Bob" });
  await page.getByRole("button", { name: "Add file", exact: true }).click();
  await expectOwnershipProblem(page.getByRole("main"), /available offline/i);
});

test("#2998: Move file identifies the unreadable catalog blocking reassignment", async (t) => {
  const { url } = await sharedRealEditsPreview(t, { assignable: true });
  const page = await (await openBrowser(t)).newPage();
  await page.route(`**/v1/library/files/${fileId}/person`, (route) =>
    route.fulfill({
      status: 409,
      json: { error: { code: "library_truncated", reason: "unreadable", path: "Original/genome-config.toml" } },
    })
  );
  await page.goto(`${url}${personPage}`);
  await page.getByLabel("Actions for fixture.cram").click();
  await page.getByRole("button", { name: "Move to another person…" }).click();
  await page.getByRole("button", { name: "Move file", exact: true }).click();
  await expectOwnershipProblem(page.getByRole("dialog"), /couldn’t read/i);
});

test(
  "#2061: a flagged file assigned to Bob keeps its receipt and placement after reload",
  { timeout: 45_000 },
  async (t) => {
    const { url } = await sharedRealEditsPreview(t, { assignable: true });
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    await page.goto(`${url}/next/`);
    await page.getByRole("link", { name: "Choose a person", exact: true }).click();
    await page.getByLabel("Whose is it?").selectOption({ label: "Bob" });
    const inventory = page.waitForResponse((response) => response.url().endsWith("/v1/library?include_unlisted=1"));
    await page.getByRole("button", { name: "Add file", exact: true }).click();
    assert.deepEqual((await (await inventory).json()).unassigned, []);
    await page.getByRole("link", { name: "Open Bob", exact: true }).click();
    await page.getByRole("listitem").getByText("new.vcf", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    await page.reload();
    await page.getByRole("heading", { name: "Bob", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    await page.getByRole("listitem").getByText("new.vcf", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  }
);

test("#1992: a FASTQ pair is reviewed once and registers both files", { timeout: 45_000 }, async (t) => {
  const { url, disk } = await sharedRealEditsPreview(t, { paired: true });
  disk.name = "/private/review/genomes";
  const page = await (await openBrowser(t)).newPage();
  await page.goto(`${url}/next/`);
  const pairName = "reads_R1/R2_001.fastq.gz";
  await page.getByText(pairName, { exact: true }).waitFor();
  const pairRow = page.getByRole("listitem").filter({ hasText: pairName });
  assert.equal(await pairRow.locator("summary").count(), 1);
  await page.getByText(/free on genomes/).waitFor();
  assert.equal(
    await page
      .getByRole("list", { name: "Disk space" })
      .getByText(/\/private\//)
      .count(),
    0
  );
  await page.getByRole("link", { name: "Choose a person", exact: true }).press("Enter");
  // #2907 B4: direct assignment starts in review, with the contextual picker action.
  await page.getByRole("button", { name: "Change selection", exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Choose files", exact: true }).count(), 0);
  const review = page.getByRole("region", { name: "Review files" });
  await review.getByText(pairName, { exact: true }).waitFor();
  await page.waitForFunction(() => document.activeElement?.textContent === "Found 1 item");
  await review.getByLabel("Whose is it?").selectOption({ label: "Bob" });
  await page.getByRole("status").getByText("Add 1 item for Bob", { exact: true }).waitFor(); // locator-guard: dynamic — composed fixture count and person name
  await page
    .getByRole("status")
    .getByText(/Files still to add: 2/)
    .waitFor();
  const updated = page.waitForResponse((response) => response.url().endsWith("/v1/library?include_unlisted=1"));
  await page.getByRole("button", { name: "Add 1 item", exact: true }).press("Enter");
  const inventory = await (await updated).json();
  assert.deepEqual(
    inventory.people
      .find(({ name }) => name === "Bob")
      .files.map(({ name }) => name)
      .sort(),
    ["reads_R1_001.fastq.gz", "reads_R2_001.fastq.gz"]
  );
  assert.deepEqual(inventory.unassigned, []);
  await page.waitForFunction(() => document.activeElement?.textContent?.trim() === "Open Bob");
  await page.keyboard.press("Enter");
  await page.getByRole("heading", { name: "Bob" }).waitFor(); // locator-guard: dynamic — fixture person name
  await page.getByRole("link", { name: "Align to a reference" }).waitFor();
});

const numericMates = ["patient_1_val_1.fq", "patient_2_val_2.fq"];

async function numericIntake(t, { owner = false, literal = false, existing } = {}) {
  const mateNames = literal ? [...numericMates, "patient_1_val_2.fq"] : numericMates;
  const { url, people } = await sharedRealEditsPreview(t, { paired: true, mateNames });
  if (existing) {
    const name = "patient_1_val_2.fq";
    const id = "9".repeat(64);
    const path = existing === "other-folder" ? `other/${name}` : name;
    people[existing === "other-person" ? 1 : 0].files.push({
      id,
      name,
      kind: "FASTQ",
      size_bytes: 20,
      status: "ready",
      selection: { root: "root1", path, file_version: id },
    });
  }
  const page = await (await openBrowser(t)).newPage();
  const requests = [];
  page.on("request", (request) => {
    if (request.url().endsWith("/v1/library/register")) requests.push(request.postDataJSON());
  });
  await page.goto(`${url}/next/add${owner ? `/${slugFor(personId)}` : ""}`);
  const button = (name) => page.getByRole("button", { name, exact: true });
  await button("Choose files").click();
  await button("Fixture folder").click();
  const choose = (name) => page.getByRole("button", { name: new RegExp(name) }).click();
  const review = page.getByRole("region", { name: "Review files" });
  const row = (name) => review.getByRole("listitem").filter({ hasText: name });
  return { page, requests, button, choose, review, row };
}

for (const order of [numericMates, [...numericMates].reverse()]) {
  test(`#3233: Add registers R2 first when selecting ${order[0]} first`, { timeout: 45_000 }, async (t) => {
    const { page, requests, button, choose, review } = await numericIntake(t, { owner: true });
    await choose(order[0]);
    await choose("new.vcf");
    await choose(order[1]);
    await button("Review files").click();
    assert.equal(await review.getByLabel("Whose is it?").count(), 2);
    await button("Add 2 items").click();
    await page.locator(".review-actions").getByRole("link", { name: "Open Example Sample", exact: true }).waitFor();
    assert.deepEqual(
      requests.map(({ path }) => path),
      [numericMates[1], "new.vcf", numericMates[0]]
    );
    assert.ok(requests.every(({ person_id }) => person_id === personId));
  });
}

test(
  "#3233: numeric mates do not inherit an owner before a literal competitor arrives",
  { timeout: 45_000 },
  async (t) => {
    const { page, requests, button, choose, row } = await numericIntake(t, { literal: true });
    await choose(numericMates[0]);
    await button("Review files").click();
    await row(numericMates[0]).getByLabel("Whose is it?").selectOption(personId);
    await button("Change selection").click();
    await choose(numericMates[1]);
    await choose("patient_1_val_2.fq");
    await button("Review files").click();
    assert.equal(await row(numericMates[1]).getByLabel("Whose is it?").inputValue(), "");
    assert.equal(await row("patient_1_val_1/2.fq").getByLabel("Whose is it?").inputValue(), personId);
    await row(numericMates[1]).getByLabel("Whose is it?").selectOption({ label: "Bob" });
    await button("Add 2 items").click();
    await page.getByRole("link", { name: "Done", exact: true }).waitFor();
    assert.deepEqual(
      requests.map(({ path }) => path),
      [...numericMates, "patient_1_val_2.fq"]
    );
    assert.deepEqual(
      requests.map(({ person_id }) => person_id),
      [personId, "c".repeat(32), personId]
    );
  }
);

test(
  "#3233: numeric mates join only for the same destination and retry only the missing R1",
  { timeout: 45_000 },
  async (t) => {
    const { page, requests, button, choose, review, row } = await numericIntake(t);
    for (const name of numericMates) await choose(name);
    await button("Review files").click();
    const owners = review.getByLabel("Whose is it?");
    assert.equal(await owners.count(), 2);
    await row(numericMates[0]).getByLabel("Whose is it?").selectOption(personId);
    await row(numericMates[1]).getByLabel("Whose is it?").selectOption({ label: "Bob" });
    assert.equal(await owners.count(), 2);
    await row(numericMates[0]).getByLabel("Whose is it?").selectOption("");
    const firstName = row(numericMates[0]).getByLabel("Name of the new person");
    await firstName.fill("Bob");
    assert.equal(await owners.count(), 2, "An existing person and a new person with the same name are distinct");
    await firstName.fill(" Dana ");
    await row(numericMates[1]).getByLabel("Whose is it?").selectOption("");
    const secondName = row(numericMates[1]).getByLabel("Name of the new person");
    await secondName.pressSequentially("Dana B");
    assert.equal(await owners.count(), 2, "Do not merge on a matching prefix while typing");
    await secondName.fill("Dana");
    await secondName.blur();
    assert.equal(await owners.count(), 1);
    await page.route("**/v1/library/register", (route) =>
      route.request().postDataJSON().path === numericMates[0]
        ? route.fulfill({ status: 409, json: { error: { code: "library_changed" } } })
        : route.continue()
    );
    await button("Add 1 item").click();
    await page.getByRole("alert").filter({ hasText: "The library changed" }).waitFor();
    await page.unroute("**/v1/library/register");
    await button("Refresh library").click();
    await button("Add file").click();
    await page.getByRole("link", { name: "Open Dana", exact: true }).waitFor();
    assert.deepEqual(
      requests.map(({ path }) => path),
      [numericMates[1], numericMates[0], numericMates[0]]
    );
    assert.equal(requests[0].name, "Dana");
    assert.ok(requests[1].person_id);
    assert.equal(requests[2].person_id, requests[1].person_id);
  }
);

for (const scope of ["same", "other-person", "other-folder"]) {
  test(
    `#3233: Add counts an existing literal FASTQ in the intended folder (${scope})`,
    { timeout: 45_000 },
    async (t) => {
      const { page, requests, button, choose, review } = await numericIntake(t, { owner: true, existing: scope });
      for (const name of numericMates) await choose(name);
      await button("Review files").click();
      const competing = scope === "same";
      assert.equal(await review.getByLabel("Whose is it?").count(), competing ? 2 : 1);
      await button(competing ? "Add 2 files" : "Add 1 item").click();
      await page.locator(".review-actions").getByRole("link", { name: "Open Example Sample", exact: true }).waitFor();
      assert.deepEqual(
        requests.map(({ path }) => path),
        competing ? numericMates : [...numericMates].reverse()
      );
    }
  );
}

for (const outcome of [
  "missing",
  "saved",
  "other-person",
  "changed-version",
  "changed-root",
  "changed-path",
  "conflict",
  "duplicate",
  "truncated",
  "stale",
  "new-person",
]) {
  test(
    `#3233: uncertain numeric R2 requires exact refreshed ownership (${outcome})`,
    { timeout: 45_000 },
    async (t) => {
      const { page, requests, button, choose, review, row } = await numericIntake(t, {
        owner: outcome !== "new-person",
      });
      for (const name of numericMates) await choose(name);
      await button("Review files").click();
      if (outcome === "new-person") {
        for (const name of numericMates) await row(name).getByLabel("Name of the new person").fill("Dana");
        await page.keyboard.press("Tab");
      }
      await page.route(
        "**/v1/library/register",
        (route) => route.fulfill({ status: 503, json: { error: { code: "unavailable" } } }),
        { times: 1 }
      );
      await button("Add 1 item").click();
      await button("Refresh library").waitFor();
      assert.deepEqual(
        requests.map(({ path }) => path),
        [numericMates[1]]
      );
      await page.route(
        "**/v1/library?*",
        async (route) => {
          const response = await route.fetch();
          const json = await response.json();
          if (outcome !== "missing") {
            const second = json.unassigned.find(({ name }) => name === numericMates[1]);
            json.unassigned = json.unassigned.filter(({ name }) => name !== numericMates[1]);
            if (outcome === "new-person") json.people.push({ id: "e".repeat(32), name: "Dana", files: [] });
            const owner = outcome === "other-person" ? 1 : outcome === "new-person" ? 2 : 0;
            if (outcome === "changed-version") second.selection.file_version = "f".repeat(64);
            if (outcome === "changed-root") second.selection.root = "root2";
            if (outcome === "changed-path") second.selection.path = `other/${second.name}`;
            if (outcome === "conflict") second.ownership_conflict = true;
            if (outcome === "truncated") json.truncated = true;
            if (outcome === "duplicate") json.people[1].files.push(second);
            json.people[owner].files.push(second);
          }
          const headers = response.headers();
          if (outcome === "stale") headers["x-wgse-library-stale"] = "1";
          await route.fulfill({ response, headers, json });
        },
        { times: 1 }
      );
      await button("Refresh library").click();
      await page.waitForFunction(() => document.activeElement?.id === "review-genomes");
      if (outcome === "saved") {
        await button("Refresh library").waitFor({ state: "hidden" });
        assert.equal(await review.getByRole("alert").count(), 0);
        await button("Add file").click();
        await page.locator(".review-actions").getByRole("link", { name: "Open Example Sample", exact: true }).waitFor();
        assert.deepEqual(
          requests.map(({ path }) => path),
          [numericMates[1], numericMates[0]]
        );
        assert.equal(requests[1].person_id, personId);
      } else {
        assert.equal(await button("Add file").count(), 0);
        assert.equal(await button("Choose pair again").isEnabled(), true);
        assert.equal(await button("Refresh library").isVisible(), true);
        assert.equal(await button("Refresh library").isEnabled(), true);
        const warning = await review.getByRole("alert").innerText();
        assert.ok(numericMates.every((name) => warning.includes(name)));
        assert.equal(requests.length, 1);
        if (outcome === "stale" || outcome === "truncated") {
          await page.route(
            "**/v1/library?*",
            async (route) => {
              const response = await route.fetch();
              const json = await response.json();
              const second = json.unassigned.find(({ name }) => name === numericMates[1]);
              json.unassigned = json.unassigned.filter(({ name }) => name !== numericMates[1]);
              json.people[0].files.push(second);
              await route.fulfill({ response, json });
            },
            { times: 1 }
          );
          await button("Refresh library").click();
          await button("Refresh library").waitFor({ state: "hidden" });
          assert.equal(await button("Choose pair again").count(), 0);
          assert.equal(await review.getByRole("alert").count(), 0);
          assert.equal(requests.length, 1, "Confirmation must not retry registration automatically");
          await button("Add file").click();
          await page
            .locator(".review-actions")
            .getByRole("link", { name: "Open Example Sample", exact: true })
            .waitFor();
          assert.deepEqual(
            requests.map(({ path }) => path),
            [numericMates[1], numericMates[0]]
          );
          assert.equal(requests[1].person_id, personId);
        }
        if (outcome === "missing") {
          await button("Choose pair again").click();
          for (const name of numericMates) await choose(name);
          await button("Review files").click();
          assert.equal(requests.length, 1);
          await button("Add 1 item").click();
          await page
            .locator(".review-actions")
            .getByRole("link", { name: "Open Example Sample", exact: true })
            .waitFor();
          assert.deepEqual(
            requests.map(({ path }) => path),
            [numericMates[1], numericMates[1], numericMates[0]]
          );
        }
      }
    }
  );
}

test("#3233: held-pair Refresh stays disabled during an unrelated registration", { timeout: 45_000 }, async (t) => {
  const { page, requests, button, choose, row } = await numericIntake(t, { owner: true });
  for (const name of [...numericMates, "new.vcf"]) await choose(name);
  await button("Review files").click();
  await page.route(
    "**/v1/library/register",
    (route) => route.fulfill({ status: 503, json: { error: { code: "unavailable" } } }),
    { times: 1 }
  );
  await button("Add 2 items").click();
  await button("Refresh library").click();
  await page.waitForFunction(() => document.activeElement?.id === "review-genomes");
  assert.equal(await button("Choose pair again").isEnabled(), true);
  const refresh = button("Refresh library");
  assert.equal(await refresh.isEnabled(), true);

  const releaseRegistration = Promise.withResolvers();
  t.after(() => releaseRegistration.resolve());
  await page.route(
    "**/v1/library/register",
    async (route) => {
      await releaseRegistration.promise;
      await route.continue();
    },
    { times: 1 }
  );
  const pending = page.waitForRequest("**/v1/library/register");
  try {
    await button("Add file").click();
    assert.equal((await pending).postDataJSON().path, "new.vcf");
    assert.equal(await refresh.isVisible(), true);
    assert.equal(await refresh.isDisabled(), true, "Refresh must not change destinations during a save");
  } finally {
    releaseRegistration.resolve();
  }
  await row("new.vcf").getByRole("link", { name: "Open Example Sample", exact: true }).waitFor();
  await refresh.and(page.locator(":enabled")).waitFor();
  assert.equal(await refresh.isEnabled(), true);
  assert.equal(await button("Choose pair again").isEnabled(), true);
  assert.deepEqual(
    requests.map(({ path }) => path),
    [numericMates[1], "new.vcf"]
  );
});

test(
  "#3233: unresolved numeric pair stays held across regrouping without blocking unrelated requests",
  { timeout: 45_000 },
  async (t) => {
    const { page, requests, button, choose } = await numericIntake(t, { owner: true, literal: true });
    for (const name of [...numericMates, "new.vcf"]) await choose(name);
    await button("Review files").click();
    await page.route(
      "**/v1/library/register",
      (route) => route.fulfill({ status: 503, json: { error: { code: "unavailable" } } }),
      { times: 1 }
    );
    await button("Add 2 items").click();
    await button("Refresh library").click();
    await page.waitForFunction(() => document.activeElement?.id === "review-genomes");
    assert.equal(await button("Refresh library").isVisible(), true);
    assert.equal(await button("Add file").count(), 1);
    await button("Change selection").click();
    await choose("patient_1_val_2.fq");
    await button("Review files").click();
    await button("Add 2 files").click();
    await button("Choose pair again").click();
    assert.deepEqual(
      requests.map(({ path }) => path),
      [numericMates[1], "new.vcf", "patient_1_val_2.fq"]
    );
    for (const name of numericMates)
      assert.equal(await page.getByRole("button", { name }).getAttribute("aria-pressed"), "false");
    assert.equal(await page.getByRole("button", { name: "new.vcf" }).getAttribute("aria-pressed"), "true"); // locator-guard: dynamic — retained fixture filename
    assert.equal(requests.length, 3);
  }
);

test("#2091: Add gives a later FASTQ mate the person from the first mate’s receipt", { timeout: 45_000 }, async (t) => {
  const { url } = await sharedRealEditsPreview(t, { paired: true });
  const page = await (await openBrowser(t)).newPage();
  await page.goto(`${url}/next/add`);
  const button = (name) => page.getByRole("button", { name, exact: true });
  await button("Choose files").click();
  await button("Fixture folder").click();
  await page.getByRole("button", { name: /reads_R1_001/ }).click();
  await button("Review files").click();
  const review = page.getByRole("region", { name: "Review files" });
  await review.getByText("Fixture folder", { exact: false }).waitFor(); // locator-guard: dynamic — fixture directory name
  await review.getByText("Not aligned yet", { exact: true }).waitFor();
  await review.getByLabel("Name of the new person").fill("Dana");
  await page.getByRole("status").getByText("Add 1 file for a new person", { exact: true }).waitFor();
  await button("Add file").click();
  await page.getByRole("link", { name: "Open Dana" }).waitFor();
  await button("Choose files").click();
  await page.getByRole("button", { name: /reads_R2_001/ }).click();
  await button("Review files").click();
  assert.equal(await review.getByLabel("Whose is it?").locator("option:checked").textContent(), "Dana");
  const updated = page.waitForResponse((response) => response.url().endsWith("/v1/library?include_unlisted=1"));
  await button("Add file").click();
  const { people } = await (await updated).json();
  const dana = people.filter(({ name }) => name === "Dana");
  assert.equal(dana.length, 1);
  assert.deepEqual(
    dana[0].files.map(({ name }) => name),
    ["reads_R1_001.fastq.gz", "reads_R2_001.fastq.gz"]
  );
});

test("#1992: person shortcuts prefill tools only from the scoped Library", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
  const browser = await openBrowser(t);
  const page = await browser.newPage();
  const readsId = "c".repeat(64);
  const foreignId = "d".repeat(64);
  const callsId = "f".repeat(64);
  const readsPath = "/fixture/sample/reads.fq.gz";
  const callsPath = "/fixture/sample/calls.vcf.gz";
  const inventory = {
    people: [
      {
        id: personId,
        name: "Example Sample",
        files: [
          {
            id: fileId,
            name: "fixture.cram",
            kind: "CRAM",
            location: fixtureLocation,
            size_bytes: 4096,
            status: "ready",
          },
          { id: readsId, name: "reads.fq.gz", kind: "FASTQ", location: readsPath, size_bytes: 4096, status: "ready" },
          { id: callsId, name: "calls.vcf.gz", kind: "VCF", location: callsPath, size_bytes: 4096, status: "ready" },
        ],
      },
      {
        id: "e".repeat(32),
        name: "Another person",
        files: [
          {
            id: foreignId,
            name: "other.bam",
            kind: "BAM",
            location: "/fixture/other.bam",
            size_bytes: 4096,
            status: "ready",
          },
        ],
      },
    ],
    unassigned: [],
  };
  await page.route("**/v1/library", (route) => route.fulfill({ json: inventory }));
  const ops = [
    { op: "qc/coverage", kind: "query", summary: "Coverage" },
    { op: "reads/align", kind: "job", summary: "Align FASTQ" },
    { op: "lineage/y-str", kind: "job", summary: "Y-STR" },
    { op: "ancestry/relate", kind: "job", summary: "Relatedness" },
  ];
  await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops } }));
  const path = { type: "string", format: "path" };
  for (const [operation, field, label, schema] of [
    [ops[0], "input", "Input file", path],
    [ops[1], "r1", "Read 1", path],
    [ops[2], "input", "Alignment", path],
    [ops[3], "inputs", "Input files", { type: "array", items: path }],
  ]) {
    await page.route(`**/v1/ops/${operation.op}`, (route) =>
      route.fulfill({
        json: {
          ...operation,
          certification: "Tested",
          command: "",
          params: { properties: { [field]: { ...schema, "x-ui-label": label } } },
        },
      })
    );
  }
  await page.goto(`${url}${personPage}`);
  // Owner review: FASTQ beside an alignment are raw reads, not "Needs aligning".
  const readsCard = page.getByRole("listitem").filter({ hasText: "reads.fq.gz" });
  await readsCard.getByText("Raw reads", { exact: true }).waitFor();
  // #2907 B10: common alignment guidance is beside the list, not repeated in FASTQ rows.
  await page.getByText(/Analyses use fixture\.cram/).waitFor();
  assert.equal(await readsCard.getByText(/Analyses use fixture\.cram/).count(), 0);
  assert.equal(await page.getByText("Needs aligning").count(), 0); // locator-guard: dynamic — assert obsolete copy stays absent
  const coverage = page.getByRole("link", { name: "Check a genome file" });
  const changeSource = page.getByRole("button", { name: "Change", exact: true });
  assert.match(await coverage.getAttribute("href"), /^\/next\/task\/check\/example-sample-[0-9a-z]{6}$/);
  await coverage.click();
  await page
    .getByRole("navigation", { name: "Choose what to do" })
    .getByRole("link", { name: "Quick coverage estimate", exact: true })
    .click();
  await page.waitForURL(/\/next\/task\/check\/example-sample-[0-9a-z]{6}\?tool=coverage-sample$/);
  await changeSource.click();
  const input = page.getByRole("textbox", { name: "Input file", exact: true });
  assert.equal(await input.inputValue(), fixtureLocation);
  await page.goto(`${url}/next/task/check/${slugFor(personId)}/${slugFor(foreignId)}?tool=coverage-sample`);
  await page.getByText("The linked file is not available for this operation.").waitFor();
  assert.equal(await input.inputValue(), "");
  await page.goto(`${url}${personPage}`);
  await page.getByRole("link", { name: "More tasks for Example Sample", exact: true }).click();
  await page.getByRole("link", { name: /^Align to a reference/ }).click();
  await page.waitForURL(/\/next\/task\/align\/example-sample-[0-9a-z]{6}$/);
  await page
    .getByRole("navigation", { name: "Choose what to do" })
    .getByRole("link", { name: "Align FASTQ", exact: true })
    .click();
  const read1 = page.getByRole("textbox", { name: "Read 1", exact: true });
  assert.equal(await read1.inputValue(), "");
  await page.goto(`${url}/next/task/align/${slugFor(personId)}/${slugFor(readsId)}?tool=align`);
  await changeSource.click();
  assert.equal(await read1.inputValue(), readsPath);
  await page.goto(`${url}${personPage}`);
  await page.getByRole("link", { name: "Haplogroups and Ancestral Roots", exact: true }).click();
  const source = page.getByRole("region", { name: "Source file", exact: true });
  await source.getByText("fixture.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  const ancestryUrl = page.url();
  await page.getByText("All options", { exact: true }).click();
  const [strEstimate] = await Promise.all([
    page.waitForRequest(
      (request) => request.url().endsWith("/v1/estimate") && request.postDataJSON()?.op === "lineage/y-str"
    ),
    page.getByRole("combobox", { name: "Choose what to do", exact: true }).selectOption("lineage/y-str"),
  ]);
  assert.equal(strEstimate.postDataJSON().params.input, fixtureLocation);

  await page.goto(`${url}/next/task/haplogroups/${slugFor(personId)}/${slugFor(foreignId)}`);
  await source.getByRole("button", { name: "Change person or file…" }).click();
  const sourceDialog = page.getByRole("dialog", { name: "Choose a person and file" });
  const ownedAlignment = sourceDialog.getByRole("button", { name: /fixture\.cram/ });
  assert.notEqual(await ownedAlignment.getAttribute("aria-pressed"), "true");
  const foreignAlignment = sourceDialog.getByRole("button", { name: /other\.bam/ });
  assert.equal(await foreignAlignment.count(), 1);
  assert.notEqual(await foreignAlignment.getAttribute("aria-pressed"), "true");
  await page.keyboard.press("Escape");

  await page.goto(ancestryUrl);
  await page.getByRole("link", { name: /Relatedness/ }).click();
  const sample = page.getByRole("checkbox", { name: "Example Sample" });
  const other = page.getByRole("checkbox", { name: "Another person" });
  await page.getByText("1 file selected", { exact: true }).waitFor();
  assert.equal(await sample.isChecked(), true);
  assert.equal(await other.isChecked(), false);
  const changeFile = page.getByRole("combobox", { name: "Change file for Example Sample" });
  await changeFile.selectOption(callsId);
  const sourceParams = new URL(page.url()).searchParams.getAll("source");
  assert.equal(sourceParams.length, 1);
  assert.match(sourceParams[0], /^calls-vcf-gz-[0-9a-z]{6}$/);
  await page.goto(`${url}/next/task/relatives/${slugFor(personId)}/${slugFor(foreignId)}`);
  await page.getByText("A linked file is not available for this operation. Review the selection.").waitFor();
  await page.getByText("0 files selected", { exact: true }).waitFor();
  assert.equal(await other.isChecked(), false);

  await page.goto(`${url}/next/task/relatives/${slugFor(personId)}/${slugFor(fileId)}`);
  const releaseLibrary = Promise.withResolvers();
  await page.unroute("**/v1/library");
  await page.route("**/v1/library", async (route) => {
    await releaseLibrary.promise;
    await route.fulfill({ json: inventory });
  });
  await page.route(/\/v1\/browse\?/, (route) =>
    route.fulfill({
      json: new URL(route.request().url()).searchParams.has("root")
        ? {
            folder: "/fixture",
            entries: [
              {
                root: "root",
                path: "edited-before-library.bam",
                name: "edited-before-library.bam",
                kind: "BAM",
                absolute: "/fixture/edited-before-library.bam",
              },
            ],
          }
        : { entries: [{ root: "root", path: "", name: "Allowed", kind: "directory", absolute: "/fixture" }] },
    })
  );
  await page.reload();
  try {
    await page.getByRole("button", { name: "Add a file…" }).click();
    const picker = page.getByRole("dialog", { name: "Choose input file" });
    await picker.getByRole("button", { name: "Allowed", exact: true }).click(); // locator-guard: dynamic — fixture directory name
    await picker.getByRole("button", { name: "edited-before-library.bam" }).click(); // locator-guard: dynamic — fixture filename
  } finally {
    releaseLibrary.resolve();
  }
  await sample.waitFor();
  assert.equal(await sample.isChecked(), false);
  await page.getByRole("button", { name: "Remove edited-before-library.bam" }).waitFor();
  await page.getByText("1 file selected", { exact: true }).waitFor();
});

test("#1992: library exposes readiness and person pages show only known results", { timeout: 45_000 }, async (t) => {
  const { discovery } = await realFixture(t, { withResult: true });
  const url = await startPreview(t, ["--api", "real", "--server-json", discovery]);
  const browser = await openBrowser(t);
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  await page.route("**/v1/jobs?detail=1", (route) =>
    route.fulfill({
      json: {
        jobs: [{ id: "export-fixture", op: "microarray/make", status: "succeeded", created: "2026-01-01T10:00:00Z" }],
      },
    })
  );
  await page.goto(`${url}/next/`);
  const source = page.getByRole("row").filter({ hasText: "Example Sample" });
  await source.getByText("1 CRAM", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
  await source.getByText("GRCh38", { exact: true }).waitFor();
  await source.getByText("≈ 30×", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
  await page.getByText("1 file can’t be used yet", { exact: true }).waitFor();
  await page.locator("aside").getByRole("button", { name: "Review fix" }).click();
  await page.getByRole("dialog").getByText("Needs index", { exact: true }).waitFor();
  await page.keyboard.press("Escape");
  await assertMainFits(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.keyboard.press("Control+k");
  await page.getByRole("dialog", { name: "Search people, files and tools" }).getByRole("searchbox").fill("son");
  await page.keyboard.press("Enter");
  await page.getByRole("heading", { name: "Example Sample" }).waitFor();
  const sourceCard = page.getByRole("listitem").filter({ hasText: "fixture.cram" });
  const coverage = page.getByRole("region", { name: "Coverage", exact: true });
  await coverage.getByText("fixture.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  const filesHeading = await page.getByRole("heading", { name: "Files", exact: true }).elementHandle();
  assert.equal(
    await coverage.evaluate(
      (section, files) => Boolean(section.compareDocumentPosition(files) & section.DOCUMENT_POSITION_FOLLOWING),
      filesHeading
    ),
    true,
    "Coverage sits above Files, like the other person sections"
  );
  await coverage.getByRole("link", { name: "Detailed coverage", exact: true }).waitFor();
  // #2907 ann-0da03122 keeps person sequencing details collapsed until requested.
  const sequencingDetails = coverage.locator("details").filter({ hasText: "Sequencing details" });
  assert.equal(await sequencingDetails.evaluate((details) => details.open), false);
  assert.equal(await coverage.getByText("GRCh38 · hs38", { exact: true }).isVisible(), false); // locator-guard: dynamic — fixture-derived reference label
  await sequencingDetails.locator("summary").click();
  assert.equal(await sequencingDetails.evaluate((details) => details.open), true);
  await coverage.getByText("GRCh38 · hs38", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived reference label
  await page
    .getByRole("row")
    .filter({ hasText: "dna-test.txt" })
    .getByText("Derived from: fixture.cram", { exact: true })
    .waitFor();
  assert.equal(await page.getByRole("listitem").getByText("calls.vcf.gz", { exact: true }).count(), 0); // locator-guard: dynamic — fixture filename
  const result = page.getByRole("link", { name: "View result" });
  assert.equal(await result.getAttribute("href"), "/next/jobs/export-fixture");
  assert.equal(
    await page.getByRole("link", { name: "Microarray files ready" }).getAttribute("href"),
    "/next/jobs/export-fixture"
  );
  assert.equal(
    await coverage.getByRole("link", { name: "reference" }).getAttribute("href"),
    "/next/learn/glossary/reference"
  );
  const cram = sourceCard.getByRole("link", { name: "CRAM", exact: true });
  await cram.focus();
  const definition = sourceCard.getByRole("tooltip");
  await definition.waitFor();
  assert.ok(
    await definition.evaluate((bubble) => bubble.scrollWidth <= bubble.clientWidth),
    "The CRAM definition fits inside the tooltip even though the file tag does not wrap"
  );
  await cram.click();
  await page.getByRole("heading", { name: "Glossary", exact: true }).waitFor();
  assert.equal(new URL(page.url()).pathname, "/next/learn/glossary/cram");
  await page.goBack();
  await page.getByRole("heading", { name: "Example Sample" }).waitFor();
});

test(
  "#2061: a sample-selected kit keeps its folder placement without inferred ownership",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    const kit = "shared_Bob_23andMe_V3.txt";
    await page.route("**/v1/library", (route) =>
      route.fulfill({
        json: {
          people: [
            {
              id: "alice",
              name: "Alice",
              files: [
                { id: "shared", name: "shared.vcf", kind: "VCF", size_bytes: 4096, status: "ready" },
                {
                  id: "bob-kit",
                  name: kit,
                  kind: "RAW",
                  size_bytes: 4096,
                  status: "ready",
                  job: "export-bob",
                  source_ids: ["shared"],
                  sources_complete: true,
                  person_sources_complete: false,
                },
              ],
            },
            {
              id: "bob",
              name: "Bob",
              files: [{ id: "bob-file", name: "bob.vcf", kind: "VCF", size_bytes: 4096, status: "ready" }],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route("**/v1/jobs?detail=1", (route) =>
      route.fulfill({
        json: {
          jobs: [{ id: "export-bob", op: "microarray/make", status: "succeeded", created: "2026-01-01T10:00:00Z" }],
        },
      })
    );
    await page.goto(`${url}/next/`);
    const alice = page.getByRole("row").filter({ has: page.getByRole("link", { name: "Alice", exact: true }) }); // locator-guard: dynamic — fixture person name
    await alice.getByText("1 VCF · 1 microarray", { exact: true }).waitFor(); // locator-guard: dynamic — composed fixture counts
    const navigation = page.getByRole("navigation", { name: "WGS Extract" });
    for (const name of ["Alice", "Bob"]) {
      await navigation.getByRole("link", { name: new RegExp(`^${name}\\b`) }).click();
      await page.getByRole("heading", { name, exact: true }).waitFor();
      if (name === "Alice") await page.locator("main").getByRole("list").getByText(kit, { exact: true }).waitFor();
      else assert.equal(await page.locator("main").getByText(kit, { exact: true }).count(), 0);
      await page.getByText("No results linked to these files yet.").waitFor();
      assert.equal(await page.getByRole("link", { name: "Microarray files ready" }).count(), 0);
      assert.equal(await page.getByRole("link", { name: "View result" }).count(), 0);
    }
  }
);

async function openLibraryPerson(t, { people, unassigned = [], jobs }, id) {
  const url = await startPreview(t);
  const page = await (await openBrowser(t)).newPage();
  await page.route("**/v1/library", (route) => route.fulfill({ json: { people, unassigned } }));
  await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs } }));
  await page.goto(`${url}/next/people/${slugFor(id)}`);
  return page;
}

test(
  "Next UI review: Library and person files share facts, statuses and stable actions",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await openBrowser(t)).newPage({ viewport: { width: 900, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-host";
    });
    const fixture = (id, name, kind, facts = {}) => ({
      id,
      name,
      kind,
      size_bytes: 16e6,
      status: "ready",
      origin: "lab",
      folder: "sample/input",
      location: `/fixture/sample/input/${name}`,
      ...facts,
    });
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({
        json: {
          version: "fixture",
          people: [
            {
              id: "ada",
              name: "Ada",
              files: [
                fixture("kit", "genotyping.txt", "RAW", { build: "GRCh37", kit: "Illumina GSA" }),
                fixture("cram", "aligned.cram", "CRAM", {
                  build: "GRCh38",
                  ref: "hs38DH",
                  depth: 33.6,
                  readiness: { coordinate_sorted: true },
                }),
                fixture("r1", "reads.1.fq.gz", "FASTQ"),
                fixture("r2", "reads.2.fq.gz", "FASTQ"),
                fixture("calls", "calls.g.vcf.gz", "gVCF", { caller: "bcftools" }),
                fixture("merged", "merged.vcf.gz", "VCF", { readiness: { possible_source_names: ["calls.g.vcf.gz"] } }),
                fixture("original", "original.vcf", "VCF", { compressed_copy_id: "compressed" }),
                fixture("compressed", "original.vcf.gz", "VCF"),
                fixture("unverified", "unverified.bam", "BAM"),
                fixture("pending", "making.cram", "CRAM", { job: "align", status: "being_made" }),
              ],
            },
          ],
          unassigned: [fixture("other", "other.bcf", "BCF")],
        },
      })
    );
    await page.route("**/api/next/jobs?detail=1", (route) =>
      route.fulfill({
        json: {
          complete: true,
          jobs: [{ id: "align", op: "reads/align", status: "queued", created: "2026-01-01T10:00:00Z" }],
        },
      })
    );

    await page.goto(`${url}/next/`);
    const adaSummary = page.getByRole("row").filter({ has: page.getByRole("link", { name: "Ada", exact: true }) }); // locator-guard: dynamic — fixture person name
    await adaSummary.getByText("2 CRAM · 1 BAM · 2 VCF · 1 gVCF · 2 FASTQ · 1 microarray", { exact: true }).waitFor(); // locator-guard: dynamic — composed fixture counts
    await adaSummary.getByText("GRCh38 · GRCh37", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived reference label
    await adaSummary.getByText("33.6×", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    await adaSummary.getByText("1 file needs a fix", { exact: true }).waitFor();
    await page
      .getByRole("region", { name: "Not assigned", exact: true })
      .getByText("other.bcf", { exact: true }) // locator-guard: dynamic — fixture filename
      .waitFor();

    for (const [hash, role] of [
      [`people/${slugFor("ada")}`, "listitem"],
      ["", "row"],
    ]) {
      await page.goto(`${url}/next/${hash}`);
      if (hash === "") await page.getByText("All files", { exact: true }).click();
      const fileRow = (name) =>
        page
          .getByRole(hash === "" && name === "other.bcf" ? "listitem" : role)
          .filter({ has: page.getByText(name, { exact: true }) });
      for (const [name, status, facts] of [
        ["genotyping.txt", "Ready", /GRCh37 · 16 MB · Illumina GSA/],
        ["aligned.cram", "Ready", /GRCh38 · hs38DH · 16 MB · 33.6× mean depth/],
        ["reads.1/2.fq.gz", "Raw reads", /32 MB · Paired R1\/R2/],
        ["calls.g.vcf.gz", "Ready", /16 MB · Caller: bcftools/],
        ["merged.vcf.gz", "Needs a fix", /16 MB/],
        ["original.vcf", "Ready", /16 MB/],
        ["unverified.bam", "Check before use", /16 MB/],
        ["making.cram", "Being made", /16 MB/],
        ...(role === "row" ? [["other.bcf", "Ready", /16 MB/]] : []),
      ]) {
        const row = fileRow(name);
        await row.getByText(status, { exact: true }).waitFor();
        await row.getByText("sample/input", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
        assert.match((await row.locator(".file-metadata").textContent()).replace(/\s+/g, " "), facts);
        await row.getByLabel(`Actions for ${name}`, { exact: true }).waitFor();
      }
      assert.equal(await page.getByText("reads.2.fq.gz", { exact: true }).count(), 0, "FASTQ mates share one row"); // locator-guard: dynamic — fixture filename
      assert.equal(await page.getByText("original.vcf.gz", { exact: true }).count(), 0, "Copy stays with its source"); // locator-guard: dynamic — fixture filename
      assert.equal(await page.getByText(/not sequencing reads/i).count(), 0);
      await fileRow("original.vcf").getByRole("button", { name: "Open original.vcf.gz in genome viewer" }).waitFor();

      const merged = fileRow("merged.vcf.gz");
      await merged.getByText("Use the files it was combined from").waitFor();
      const view = merged.getByRole("button", { name: "Open merged.vcf.gz in genome viewer" });
      await view.scrollIntoViewIfNeeded();
      const menu = merged.getByLabel("Actions for merged.vcf.gz", { exact: true });
      const before = [await merged.boundingBox(), await view.boundingBox()];
      await menu.press("Enter");
      await merged.getByRole("button", { name: "Review fix" }).waitFor();
      assert.deepEqual([await merged.boundingBox(), await view.boundingBox()], before);
      await page.keyboard.press("Escape");
      await merged.getByRole("button", { name: "Review fix" }).waitFor({ state: "hidden" });
      assert.equal(await menu.evaluate((element) => element === document.activeElement), true);
      await menu.click();
      await merged.getByRole("button", { name: "Review fix" }).waitFor();
      await merged.getByText("Needs a fix", { exact: true }).click();
      await merged.getByRole("button", { name: "Review fix" }).waitFor({ state: "hidden" });
      await assertMainFits(page);

      if (role === "listitem") {
        const kit = fileRow("genotyping.txt").getByRole("link", { name: "Estimate Mixture", exact: true });
        await kit.focus();
        assert.match(
          await kit.getAttribute("href"),
          /^\/next\/task\/haplogroups\/ada-[0-9a-z]{6}\/genotyping-txt-[0-9a-z]{6}$/
        );
        assert.equal(
          await kit.evaluate(
            (element) => element.ownerDocument.defaultView.getComputedStyle(element).textDecorationLine
          ),
          "none"
        );
        assert.ok((await kit.boundingBox()).height >= 24, "The CTA has a keyboard-focusable button-sized target");
        assert.match(await kit.getAttribute("class"), /\bui-button\b/);
        assert.equal(await page.locator(".source-files [data-kind='primary']").count(), 0);
        assert.equal(await page.getByRole("link", { name: "Add a file for Ada" }).getAttribute("data-kind"), "primary");
        // #2907 B10: raw-read guidance appears once outside the file rows.
        await page.getByText(/Analyses use aligned\.cram/).waitFor();
        assert.equal(await page.getByText(/Analyses use aligned\.cram/).count(), 1);
        assert.equal(
          await fileRow("reads.1/2.fq.gz")
            .getByText(/Analyses use aligned\.cram/)
            .count(),
          0
        );
        await fileRow("unverified.bam").getByRole("button", { name: "View coverage" }).press("Enter");
        assert.equal(await page.getByRole("combobox", { name: "Sequencing file" }).inputValue(), "unverified");
      }
    }
  }
);

test(
  "The VCF-only person explanation links directly to the lesson on missing calls",
  { timeout: 45_000 },
  async (t) => {
    const page = await openLibraryPerson(
      t,
      {
        people: [
          {
            id: "ada",
            name: "Ada",
            files: [{ id: "calls", name: "calls.vcf.gz", kind: "VCF", size_bytes: 4096, status: "ready" }],
          },
        ],
        jobs: [],
      },
      "ada"
    );
    const vcfTerm = page.getByRole("button", { name: "VCF", exact: true });
    await vcfTerm.click();
    const vcfTooltip = page.getByRole("tooltip");
    await vcfTooltip.waitFor();
    assert.match(await vcfTooltip.innerText(), /chromosome positions where a sample differs/);
    await page.keyboard.press("Escape");
    await vcfTooltip.waitFor({ state: "hidden" });
    await page.getByRole("link", { name: "Why missing from a VCF is not a reference call" }).click();
    await page
      .locator("#missing:focus")
      .getByRole("heading", { name: "Why an unlisted site in a plain VCF stays unknown" })
      .waitFor();
  }
);

test(
  "#2091: reassigned kit and reads remain visible on their new owner’s person page",
  { timeout: 45_000 },
  async (t) => {
    const derived = { size_bytes: 4096, status: "ready", source_ids: ["original"], person_sources_complete: true };
    const page = await openLibraryPerson(
      t,
      {
        people: [
          {
            id: "alice",
            name: "Alice",
            files: [{ id: "original", name: "alice.bam", kind: "BAM", size_bytes: 4096, status: "ready" }],
          },
          {
            id: "bob",
            name: "Bob",
            files: [
              { ...derived, id: "kit", name: "shared-kit.txt", kind: "RAW", job: "shared-export" },
              { ...derived, id: "reads", name: "shared-reads.fastq.gz", kind: "FASTQ", job: "shared-reads" },
            ],
          },
        ],
        jobs: [
          { id: "shared-export", op: "microarray/make", status: "succeeded", created: "2026-01-01T10:00:00Z" },
          {
            id: "shared-reads",
            op: "reads/convert",
            recipe_selector: "fastq",
            status: "succeeded",
            created: "2026-01-01T10:00:00Z",
          },
        ],
      },
      "bob"
    );
    await page.getByRole("listitem").getByText("shared-kit.txt", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    await page.getByRole("listitem").getByText("shared-reads.fastq.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    await page.getByText("No results linked to these files yet.").waitFor();
    await page
      .getByRole("navigation", { name: "WGS Extract" })
      .getByRole("link", { name: /^Alice\b/ })
      .click();
    await page.getByRole("row").getByText("shared-kit.txt", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  }
);

test("#2091: a reads-only person page links to an alignment saved elsewhere", { timeout: 45_000 }, async (t) => {
  const page = await openLibraryPerson(
    t,
    {
      people: [
        {
          id: "alice",
          name: "Alice",
          files: [{ id: "reads", name: "reads.fastq.gz", kind: "FASTQ", size_bytes: 4096, status: "ready" }],
        },
      ],
      unassigned: [
        {
          id: "alignment",
          name: "aligned.cram",
          kind: "CRAM",
          size_bytes: 4096,
          status: "ready",
          source_ids: ["reads"],
          person_sources_complete: true,
          job: "align-reads",
        },
      ],
      jobs: [{ id: "align-reads", op: "reads/align", status: "succeeded", created: "2026-01-01T10:00:00Z" }],
    },
    "alice"
  );
  await page.getByRole("listitem").getByText("reads.fastq.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  const alignment = page.getByRole("row").filter({ hasText: "aligned.cram" });
  assert.equal(
    await alignment.getByRole("link", { name: "View result" }).getAttribute("href"),
    "/next/jobs/align-reads"
  );
});

test(
  "#2091: Estimate coverage points to the preferred realignment without a measurement",
  { timeout: 45_000 },
  async (t) => {
    const page = await openLibraryPerson(
      t,
      {
        people: [
          {
            id: "alice",
            name: "Alice",
            files: [
              {
                id: "original",
                name: "original.bam",
                kind: "BAM",
                location: "/fixture/alice/original.bam",
                size_bytes: 4096,
                status: "ready",
                build: "GRCh38",
                ref: "hs38DH",
                depth: 34.1,
                coverage: {
                  job_id: "original-coverage",
                  scope: "whole_file",
                  sampled: true,
                  depth_method: "sampled_windows",
                  mean_depth: 34.1,
                  mapped_pct: 97.8,
                  read_length: 148.8,
                  paired: true,
                  chromosomes: [
                    ...Array.from({ length: 22 }, (_, i) => ({ name: `chr${i + 1}`, depth: 34 + ((i * 13) % 9) - 4 })),
                    { name: "chrX", depth: 17 },
                    { name: "chrY", depth: 16 },
                    { name: "chrUn", depth: 1_000 },
                    { name: "chrM", depth: 2_140 },
                  ],
                },
              },
              {
                id: "aligned",
                name: "aligned.cram",
                kind: "CRAM",
                location: "/fixture/alice/aligned.cram",
                size_bytes: 4096,
                status: "ready",
                source_ids: ["original"],
                person_sources_complete: true,
                job: "realign-reads",
              },
            ],
          },
        ],
        jobs: [{ id: "realign-reads", op: "reads/realign", status: "succeeded", created: "2026-01-01T10:00:00Z" }],
      },
      "alice"
    );
    await page.getByText("Suggested for new analyses", { exact: true }).waitFor();
    await page.getByText("Why make a new alignment?", { exact: true }).press("Enter");
    await page.getByText(/The original remains in the Library/).waitFor();
    assert.match(
      await page.getByRole("link", { name: "Check a genome file" }).getAttribute("href"),
      /^\/next\/task\/check\/alice-[0-9a-z]{6}$/
    );
    assert.match(
      await page.getByRole("link", { name: "Haplogroups and Ancestral Roots", exact: true }).getAttribute("href"),
      /^\/next\/task\/haplogroups\/alice-[0-9a-z]{6}\/aligned-cram-[0-9a-z]{6}$/
    );
    const coverage = page.getByRole("region", { name: "Coverage", exact: true });
    const file = coverage.getByLabel("Sequencing file");
    const action = coverage.getByRole("link", { name: "Detailed coverage" });
    await coverage.getByText("Run Detailed coverage to see depth by chromosome for this file.").waitFor();
    assert.equal(await file.inputValue(), "aligned");
    assert.match(
      await action.getAttribute("href"),
      /^\/next\/task\/check\/alice-[0-9a-z]{6}\/aligned-cram-[0-9a-z]{6}\?tool=coverage$/
    );

    await page.getByRole("button", { name: "≈ 34.1× mean depth · 97.8% mapped", exact: true }).press("Enter"); // locator-guard: dynamic — composed fixture alignment measurements
    assert.equal(await file.inputValue(), "original");
    assert.ok(
      await coverage
        .getByRole("heading", { name: "Coverage", exact: true })
        .evaluate((h) => h === document.activeElement)
    );
    await coverage.getByText("Mitochondrial DNA (MT)").waitFor();
    await coverage.getByRole("figure").getByText("≈ 2,140×", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    const assertFactsFit = async () => {
      for (const value of ["148.8 bp", "Paired-end", "GRCh38 · hs38DH"]) {
        const fact = coverage.getByText(value, { exact: true });
        assert.equal(
          await fact.evaluate((element) => {
            const range = element.ownerDocument.createRange();
            range.selectNodeContents(element);
            return range.getClientRects().length;
          }),
          1,
          `${value} stays on one line`
        );
      }
    };
    await page.setViewportSize({ width: 1440, height: 900 });
    await assertFactsFit();
    assert.match(
      await action.getAttribute("href"),
      /^\/next\/task\/check\/alice-[0-9a-z]{6}\/original-bam-[0-9a-z]{6}\?tool=coverage$/
    );
    assert.equal(
      await coverage.getByRole("link", { name: "View saved result" }).getAttribute("href"),
      "/next/jobs/original-coverage"
    );
    const height = async (label) =>
      (await coverage.getByRole("button", { name: label }).locator(".depth-bar").boundingBox())?.height ?? 0;
    const autosome = await height("chr5: ≈ 37×");
    const x = await height("chrX: ≈ 17×");
    const y = await height("chrY: ≈ 16×");
    const clipped = await height("chrUn: ≈ 1,000× (above chart scale)");
    assert.ok(autosome > 25 && y > 10 && y < x && x < autosome * 0.6 && clipped > autosome);
    const disclosure = coverage.locator("summary").filter({ hasText: "Chromosome coverage" });
    await disclosure.click();
    const table = coverage.getByRole("table", { name: "Chromosome coverage" });
    await table.getByRole("row", { name: "chrUn ≈ 1,000×" }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    await table.getByRole("row", { name: "chrM ≈ 2,140×" }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    await disclosure.click();

    await page.setViewportSize({ width: 900, height: 900 });
    await assertMainFits(page);
    await assertFactsFit();
    const axis = coverage.getByRole("region", { name: "Nuclear chromosomes" });
    assert.ok(await axis.evaluate((plot) => plot.scrollWidth <= plot.clientWidth));
    await file.selectOption("aligned");
    await coverage.getByText("Run Detailed coverage to see depth by chromosome for this file.").waitFor();
    assert.equal(await coverage.getByRole("button", { name: "chrX: ≈ 17×" }).count(), 0); // locator-guard: dynamic — formatted fixture measurement or count
  }
);

test("Person edits use the version opened, and removing needs confirmation (#1994)", { timeout: 45_000 }, async (t) => {
  const { url } = await sharedRealEditsPreview(t);
  const browser = await openBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const second = await browser.newPage();
  await page.goto(`${url}${personPage}`);
  await second.goto(`${url}${personPage}`);
  const edit = (tab) => choosePersonAction(tab, "Edit name and details…");
  const dialog = page.getByRole("dialog");
  await edit(page);
  await dialog.getByLabel("Name", { exact: true }).fill("Stale name");
  await edit(second);
  await second.getByRole("dialog").getByLabel("Name", { exact: true }).fill("Current name");
  await second.getByRole("dialog").getByLabel("Note").fill("Synthetic note");
  await second.getByRole("dialog").getByLabel("Relationship (optional)").fill("cousin");
  await second.getByRole("button", { name: "Done" }).click();
  await second.getByRole("heading", { name: "Current name" }).waitFor(); // locator-guard: dynamic — fixture person name

  await dialog.getByRole("button", { name: "Done" }).click();
  await dialog.getByRole("alert").waitFor();
  assert.match(await dialog.getByRole("alert").textContent(), /library changed/i);
  await dialog.getByRole("button", { name: "Refresh library" }).click();
  await page.getByRole("heading", { name: "Current name" }).waitFor(); // locator-guard: dynamic — fixture person name
  await edit(page);
  assert.equal(await dialog.getByLabel("Note").inputValue(), "Synthetic note");
  assert.equal(await dialog.getByLabel("Relationship (optional)").inputValue(), "cousin");
  await mkdir(reviewOutput, { recursive: true });
  await page.screenshot({ path: `${reviewOutput}/person-edit-light.png`, animations: "disabled" });

  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  const waitForPersonSettingsFocus = () =>
    page.waitForFunction(() => document.activeElement?.getAttribute("aria-label") === "Person settings");
  await waitForPersonSettingsFocus();
  await edit(page);
  await dialog.getByLabel("Name", { exact: true }).waitFor();
  await page.keyboard.press("Escape");
  await waitForPersonSettingsFocus();
  await choosePersonAction(page, "Remove from library…");
  const removeHeading = dialog.getByRole("heading", { name: "Remove this person from the library?", exact: true });
  await removeHeading.waitFor();
  assert.equal(await removeHeading.evaluate((heading) => heading === document.activeElement), true);
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await waitForPersonSettingsFocus();
  await choosePersonAction(page, "Remove from library…");
  await removeHeading.waitFor();
  assert.equal(await removeHeading.evaluate((heading) => heading === document.activeElement), true);
  await page.keyboard.press("Escape");
  await waitForPersonSettingsFocus();
  await page.getByRole("heading", { name: "Current name" }).waitFor(); // locator-guard: dynamic — fixture person name
  await page.getByRole("listitem").getByText("fixture.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  await page.emulateMedia({ colorScheme: "dark" });
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  await choosePersonAction(page, "Remove from library…");
  await page.screenshot({ path: `${reviewOutput}/person-remove-dark.png`, animations: "disabled" });
  await dialog.getByRole("button", { name: "Remove person", exact: true }).click();
  await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
  const unassignedRegion = page.getByRole("region", { name: "Not assigned", exact: true });
  await unassignedRegion.getByText("fixture.cram").waitFor(); // locator-guard: dynamic — fixture filename
  assert.equal(await page.getByRole("navigation").getByRole("link", { name: "Current name" }).count(), 0); // locator-guard: dynamic — fixture person name
});

test("Unlisting can be cancelled, undone, or reversed from Unlisted files (#1994)", { timeout: 45_000 }, async (t) => {
  const { url } = await sharedRealEditsPreview(t);
  const browser = await openBrowser(t);
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  await page.goto(`${url}${personPage}`);
  const row = page.getByRole("listitem").getByText("fixture.cram"); // locator-guard: dynamic — fixture filename
  const openUnlist = async () => {
    await page.getByLabel("Actions for fixture.cram").click();
    await page.getByRole("button", { name: "Remove fixture.cram from Genome (sample)", exact: true }).click();
  };
  const dialog = page.getByRole("dialog");
  await page.route(`**/api/next/files/library/${fileId}/reveal`, (route) =>
    route.fulfill({ status: 200, json: { ok: true } })
  );
  await openUnlist();
  await dialog.getByText(fixtureLocation, { exact: true }).waitFor();
  await dialog
    .getByText(
      "As a safety precaution so irreplaceable genome and sequencing files are never deleted from disk by mistake, WGS Extract only hides this file from your Library and leaves the file on disk untouched. You can show it in the library again from Unlisted files.",
      { exact: true }
    )
    .waitFor();
  await dialog
    .getByText(
      "To delete this file yourself and free disk space, remove it manually in your file manager (Finder, File Explorer, or your system file manager).",
      { exact: true }
    )
    .waitFor();
  const showInFolder = dialog.getByRole("button", { name: "Show in folder", exact: true });
  await showInFolder.waitFor();
  const revealReq = page.waitForRequest(
    (request) =>
      new URL(request.url()).pathname === `/api/next/files/library/${fileId}/reveal` && request.method() === "POST"
  );
  await showInFolder.click();
  await revealReq;
  await assertMainFits(page);
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await row.waitFor();
  for (const undo of [true, false]) {
    await openUnlist();
    await dialog.getByRole("button", { name: "Remove from Genome", exact: true }).click();
    await row.waitFor({ state: "hidden" });
    if (undo) {
      await page.getByRole("button", { name: "Undo", exact: true }).click();
      await row.waitFor();
    }
  }
  const second = await browser.newPage();
  await second.goto(`${url}${personPage}`);
  await choosePersonAction(second, "Edit name and details…");
  await second.getByRole("dialog").getByLabel("Note").fill("An edit from another tab");
  await second.getByRole("button", { name: "Done" }).click();
  await second.getByRole("dialog").waitFor({ state: "hidden" });
  await page.getByRole("button", { name: "Undo", exact: true }).click();
  await page.getByRole("alert").waitFor();
  await row.waitFor({ state: "hidden" });
  await page.goto(`${url}/next/`);
  await page.getByText("Unlisted files (1)").click(); // locator-guard: dynamic — fixture-derived count
  await page.getByRole("button", { name: `Restore fixture.cram (${fixtureLocation})` }).click();
  await dialog.getByText(fixtureLocation, { exact: true }).waitFor();
  await dialog.getByRole("button", { name: "Restore file", exact: true }).click();
  await page.getByRole("table", { name: "Library", exact: true }).getByText("1 CRAM", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
});

test("#2061: Review fix does not offer a download fix for missing references", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await openBrowser(t);
  const page = await browser.newPage();
  let catalogReference;
  await page.route("**/v1/library", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: personId,
            name: "Example Sample",
            files: [
              {
                id: fileId,
                name: "fixture.bam",
                kind: "BAM",
                build: "hg38",
                ref: "hs38",
                size_bytes: 4096,
                status: "ready",
                readiness: {
                  index: "missing",
                  coordinate_sorted: true,
                  catalog_reference: catalogReference,
                  reference_download_bytes: 1e9,
                },
              },
            ],
          },
        ],
        unassigned: [],
      },
    })
  );
  for (const status of ["installed", "unindexed", "missing", "incomplete"]) {
    catalogReference = status;
    await page.goto(`${url}/next/`);
    const review = page.getByRole("button", { name: "Review fix", exact: true });
    await review.click();
    const dialog = page.getByRole("dialog");
    await dialog.waitFor();
    assert.equal(await dialog.getByText(/^Listed download size:/).count(), 0, status);
    assert.equal(await dialog.getByRole("link", { name: "Reference data" }).count(), 0, status);
  }
});

test(
  "#2061: a job that finishes before the first Jobs snapshot refreshes the Library",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    await page.clock.setFixedTime(new Date("2026-01-01T10:00:00.500Z"));
    const complete = Promise.withResolvers();
    t.after(() => complete.resolve());
    let libraryReads = 0;
    await page.route("**/v1/library", (route) =>
      route.fulfill({
        json: {
          people: [
            {
              id: personId,
              name: "Example Sample",
              files: [
                {
                  id: fileId,
                  name: "fixture.bam",
                  kind: "BAM",
                  size_bytes: 4096,
                  status: "ready",
                  readiness: { index: ++libraryReads === 1 ? "missing" : "present", coordinate_sorted: true },
                },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route("**/v1/jobs?detail=1", async (route) => {
      await complete.promise;
      await route.fulfill({
        json: {
          jobs: [
            {
              id: "index-job",
              op: "reads/index",
              status: "succeeded",
              created: "2026-01-01T09:59:59Z",
              finished: "2026-01-01T10:00:00Z",
            },
          ],
        },
      });
    });
    await page.goto(`${url}/next/`);
    const row = page.getByRole("row").filter({ hasText: "Example Sample" });
    await row.getByText("1 file needs a fix", { exact: true }).waitFor();
    complete.resolve();
    await row.getByText("Ready", { exact: true }).waitFor();
    assert.equal(libraryReads, 2);
  }
);

test("#2061: a job first listed as succeeded refreshes Library readiness", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await openBrowser(t);
  const page = await browser.newPage();
  await page.clock.install();
  let indexed = false;
  let jobsPolls = 0;
  await page.route("**/v1/library", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: personId,
            name: "Example Sample",
            files: [
              {
                id: fileId,
                name: "fixture.bam",
                kind: "BAM",
                size_bytes: 4096,
                status: "ready",
                readiness: { index: indexed ? "present" : "missing", coordinate_sorted: true },
              },
            ],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/v1/jobs?detail=1", (route) => {
    jobsPolls += 1;
    return route.fulfill({
      json: {
        jobs: indexed
          ? [
              {
                id: "index-job",
                op: "reads/index",
                status: "succeeded",
                created: "2026-01-01T10:00:00Z",
              },
            ]
          : [],
      },
    });
  });
  const firstSnapshot = page.waitForResponse((response) => response.url().endsWith("/v1/jobs?detail=1"));
  await page.goto(`${url}/next/`);
  const row = page.getByRole("row").filter({ hasText: "Example Sample" });
  await row.getByText("1 file needs a fix", { exact: true }).waitFor();
  assert.deepEqual((await (await firstSnapshot).json()).jobs, []);
  indexed = true;
  await advancePoll(page, () => jobsPolls, /\/v1\/jobs\?detail=1$/);
  await row.getByText("Ready", { exact: true }).waitFor();
});

test(
  "#2061: the running-job card distinguishes a download step ETA from the job ETA",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    const job = {
      id: "reference-job",
      op: "ref/get",
      status: "running",
      lane: "download",
      created: "2026-01-01T10:00:00Z",
      progress: { stage: "download", message: "hs38", fraction: 0.4, fraction_scope: "step", eta_s: 240 },
    };
    await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [job] } }));
    await page.goto(`${url}/next/`);
    const card = page
      .getByRole("navigation", { name: "WGS Extract" })
      .getByRole("link", { name: /Download reference data/ });
    await card.getByText(/Downloading hs38.*4 min left in this step/).waitFor();
    job.progress = { stage: "processing", fraction: 0.6, fraction_scope: "job", eta_s: 240 };
    await page.reload();
    await card.getByText(/60%.*4 min left$/).waitFor();
  }
);

test(
  "The rail uses the Library’s active-job link to prioritize a person’s running job",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage();
    const created = "2026-01-01T10:00:00Z";
    let replay = false;
    page.setDefaultTimeout(15_000);
    await page.route("**/v1/jobs?detail=1", (route) =>
      route.fulfill({
        json: {
          jobs: [
            { id: "reference-probe", op: "ref/status", kind: "query", status: "running", created },
            { id: "dependency-probe", op: "tools/list", kind: "query", status: "running", created },
            { id: "other-job", op: "reads/align", kind: "job", status: "running", created },
            {
              id: "known-job",
              op: "reads/realign",
              kind: "job",
              status: replay ? "running" : "interrupted",
              created,
              progress: { stage: "processing", fraction: 0.47, fraction_scope: "job" },
            },
          ],
        },
      })
    );
    await page.route("**/v1/library", (route) =>
      route.fulfill({
        json: {
          people: [
            {
              id: personId,
              name: "Example person",
              files: [
                {
                  id: fileId,
                  name: "original.bam",
                  tag: "BAM",
                  build: "GRCh37",
                  path: "/fixture/original.bam",
                  size_gb: 2,
                  status: "ready",
                  ...(replay ? { active_job: "known-job" } : {}),
                },
                { id: "unrelated", name: "existing.cram", tag: "CRAM", size_gb: 1, status: "ready" },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    const nav = page.getByRole("navigation", { name: "WGS Extract" });
    const jobsLink = nav.getByRole("link", { name: /Jobs.*1 active.*Jobs needing attention: 1/ });
    await jobsLink.waitFor();
    assert.equal(await jobsLink.locator(".job-count").count(), 1);
    assert.equal(await jobsLink.locator('.rail-pip[data-status="needs_fix"]').count(), 1);
    assert.equal(await page.getByRole("banner").locator(".computer-status:not(.visually-hidden)").count(), 0);
    await page.getByRole("link", { name: "Review jobs" }).waitFor();
    await nav.getByRole("link", { name: "Example person 2 files" }).press("Enter"); // locator-guard: dynamic — composed fixture person name and count
    await page.getByText("Why make a GRCh38 copy?", { exact: true }).press("Enter");
    await page.getByRole("link", { name: "Review realignment inputs" }).waitFor();
    assert.equal(await page.getByText("Suggested for new analyses").count(), 0);
    replay = true;
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByText("A new alignment is being made").waitFor();
    await page.getByText(/original\.bam remains in the Library/).waitFor();
    const bannerLink = page.getByRole("main").getByRole("link", { name: /Realign genome.*47%/ });
    await bannerLink.waitFor();
    assert.equal(await bannerLink.getAttribute("href"), "/next/jobs/known-job");
    await page.getByText("Why make a new alignment?", { exact: true }).press("Enter");
    await page.getByRole("link", { name: "Realignment versus liftover" }).waitFor();
    assert.equal(await page.getByRole("main").locator('a[href="/next/jobs/known-job"]:visible').count(), 1);
    await bannerLink.focus();
    assert.equal(await bannerLink.evaluate((link) => document.activeElement === link), true);
    assert.equal(await nav.getByRole("link", { name: /Realign Example person/ }).count(), 0);
    await nav.getByRole("link", { name: /Align reads/ }).waitFor();
    await nav.getByRole("link", { name: "Jobs 2 active" }).waitFor();
    const unrelated = page.getByRole("listitem").filter({ hasText: "existing.cram" });
    await unrelated.getByText("existing.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    assert.equal(await unrelated.getByText("Being made", { exact: true }).count(), 0);
    assert.equal(await page.getByText("Suggested for new analyses").count(), 0);
    // Off the person page, the sidebar rail prioritizes the person's active_job over unrelated work.
    await nav.getByRole("link", { name: "Settings", exact: true }).click();
    const work = nav.getByRole("link", { name: /Realign Example person.*47%/ });
    await work.waitFor();
    assert.equal(await work.getAttribute("href"), "/next/jobs/known-job");
  }
);

test("person files use the whole column when the only task action is More tasks", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await openBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const file = {
    id: fileId,
    name: "fixture.bam",
    tag: "BAM",
    build: "GRCh37",
    path: "/fixture/fixture.bam",
    size_gb: 1,
  };
  let running = true;
  await page.route("**/v1/library", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: personId,
            name: "Example Sample",
            files: [
              running
                ? { ...file, status: "needs_fix", readiness: { index: "missing" }, active_job: "known-job" }
                : { ...file, status: "ready" },
            ],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/v1/jobs?detail=1", (route) =>
    route.fulfill({
      json: {
        jobs: running
          ? [{ id: "known-job", op: "reads/realign", status: "running", created: "2026-01-01T10:00:00Z" }]
          : [],
      },
    })
  );
  await page.goto(`${url}${personPage}`);
  await page.getByText("A new alignment is being made").waitFor();
  const moreTasks = page.getByRole("link", { name: "More tasks for Example Sample", exact: true }); // locator-guard: dynamic — fixture person name
  await moreTasks.waitFor();
  const columns = () =>
    page.locator(".person-body").evaluate((body) => {
      const contentWidth = body.querySelector(".person-content").getBoundingClientRect().width;
      return { contentWidth, bodyWidth: body.getBoundingClientRect().width };
    });
  for (const [width, theme] of [
    [1440, "light"],
    [390, "dark"],
  ]) {
    await page.setViewportSize({ width, height: 900 });
    await page.emulateMedia({ colorScheme: theme });
    const { contentWidth, bodyWidth } = await columns();
    assert.equal(contentWidth, bodyWidth, `A link alone should not reserve a sidebar: ${theme}/${width}`);
    await moreTasks.focus();
    assert.equal(await moreTasks.evaluate((link) => document.activeElement === link), true);
  }
  running = false;
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.reload();
  await moreTasks.waitFor();
  const { contentWidth, bodyWidth } = await columns();
  assert.ok(contentWidth < bodyWidth, "Available tasks still get a desktop sidebar");
});

test(
  "Home shows the v2 library, updates measured progress, and renders both themes",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    const outbound = [];
    page.on("request", (request) => {
      if (!request.url().startsWith(`${url}/`)) outbound.push(request.url());
    });

    await page.route("**/v1/disks", (route) => route.fulfill({ status: 404 }));
    await page.route("**/v1/library", (route) => route.abort(), { times: 1 });
    await page.goto(`${url}/next/`);
    const topStatus = page.getByRole("banner").getByRole("status");
    await topStatus.getByText("Disconnected", { exact: true }).waitFor();
    await page.getByRole("main").getByRole("status").getByRole("button", { name: "Try again" }).click();
    await page.getByRole("region", { name: "Not assigned", exact: true }).waitFor();
    assert.equal(await topStatus.getByText("Disconnected", { exact: true }).count(), 0);
    assert.equal(await topStatus.getByText("Demo library", { exact: true }).count(), 0); // locator-guard: dynamic — assert obsolete copy stays absent
    assert.equal(await topStatus.getByText("This computer", { exact: true }).count(), 0);
    assert.equal((await topStatus.textContent())?.trim(), "WGS Extract is ready");
    assert.equal(await page.getByRole("banner").locator(".computer-status.visually-hidden").count(), 1);
    const library = page.getByRole("table", { name: "Library", exact: true });
    assert.match(await library.textContent(), /GRCh38/);
    const { people } = await (await fetch(`${url}/v1/library`)).json();
    assert.equal(await library.locator("tbody tr").count(), people.length);
    const fixture = people
      .flatMap((person) => person.files)
      .find((file) => file.tag === "BAM" && file.kind !== file.tag && file.size_gb >= 1 && file.size_gb < 1000);
    assert.equal(await library.getByText(fixture.name, { exact: true }).count(), 0);

    const progress = library.getByRole("progressbar", { name: "Job progress" });
    const measured = 'table progress[aria-label="Job progress"][value]';
    await page.locator(measured).waitFor();
    const initial = Number(await progress.getAttribute("value"));
    await page.waitForFunction(({ previous, selector }) => Number(document.querySelector(selector)?.value) > previous, {
      previous: initial,
      selector: measured,
    });

    await mkdir(output, { recursive: true });
    await page.screenshot({ path: `${output}/home-light.png`, animations: "disabled" });
    await page.emulateMedia({ colorScheme: "dark" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await page.screenshot({ path: `${output}/home-dark.png`, animations: "disabled" });

    await page.setViewportSize({ width: 1400, height: 420 });
    const main = page.getByRole("main");
    const departure = await main.evaluate((element) => {
      element.scrollTop = 150;
      return element.scrollTop;
    });
    assert.ok(departure > 0);

    const person = page.getByRole("navigation").getByRole("link", { name: /^gordon/i });
    await person.focus();
    await page.keyboard.press("Enter");
    await page.getByRole("heading", { name: /gordon/i }).waitFor();
    assert.equal(await page.getByRole("region", { name: "Not assigned", exact: true }).count(), 0);
    const top = page.getByRole("banner");
    await top.getByRole("link", { name: "Library", exact: true }).click();
    await page.getByRole("heading", { name: "Library" }).waitFor();
    assert.equal(await main.evaluate((element) => element.scrollTop), departure);
    // #2887: the top bar scrolls with the page, so the restored scroll moves it up.
    assert.equal((await top.boundingBox()).y, -departure);

    await page.keyboard.press("Control+k");
    const palette = page.getByRole("dialog", { name: "Search people, files and tools" });
    const search = palette.getByRole("searchbox");
    await search.fill(fixture.name);
    await search.press("ArrowDown");
    await page.keyboard.press("Enter");
    await page.waitForURL(/\/next\/task\/check\//);
    await palette.waitFor({ state: "hidden" });
    await page.keyboard.press("Control+k");
    await search.fill("DeepVariant");
    await palette.getByRole("link", { name: /DeepVariant.*Find variants/i }).click();
    await page.waitForURL(/\/next\/task\/variants\?tool=deepvariant$/);
    assert.deepEqual(outbound, []);
    assert.equal((await fetch(`${url}/v1/mock/state`)).status, 404);
    assert.equal((await fetch(`${url}/v1/library`, { method: "POST" })).status, 404);

    await page.route("**/v1/library", (route) => route.fulfill({ status: 404 }));
    await page.goto(`${url}/next/`);
    await page.reload();
    await page
      .getByText("This version of WGS Extract doesn’t include a library yet. Update WGS Extract in Setup.")
      .waitFor();
    assert.equal(await page.getByRole("button", { name: "Try again" }).count(), 0);
  }
);

test(
  "#2189: Library shows one summary row per person with filtering, secondary file view, and narrow cards",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const shotsDir = fileURLToPath(new URL("../../../out/2189/", import.meta.url));
    const browserName = browser.browserType().name();
    const makeFile = (id, name, kind, extra = {}) => ({
      id,
      name,
      kind,
      location: `/fixture/${name}`,
      size_bytes: 1_500_000_000,
      status: "ready",
      readiness: { coordinate_sorted: true, index: "present" },
      ...extra,
    });
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({
        json: {
          version: "fixture-2189",
          people: [
            {
              id: "ada",
              name: "Ada Lovelace",
              relationship: "proband",
              files: [
                makeFile("ada-cram-1", "ada_wgs.cram", "CRAM", { build: "GRCh38", depth: 34.2 }),
                makeFile("ada-cram-2", "ada_long.cram", "CRAM", { build: "GRCh38", depth: 18.5 }),
                makeFile("ada-vcf", "ada_calls.vcf.gz", "VCF", { build: "GRCh38" }),
                makeFile("ada-fq1", "ada_R1.fastq.gz", "FASTQ"),
                makeFile("ada-fq2", "ada_R2.fastq.gz", "FASTQ"),
                makeFile("ada-fq3", "ada_unpaired.fastq.gz", "FASTQ"),
                makeFile("ada-kit", "ada_23andme.txt", "RAW", { build: "GRCh37", size_bytes: 20_000_000 }),
              ],
            },
            {
              id: "gordon",
              name: "Gordon McDonald",
              relationship: "father",
              files: [
                makeFile("gordon-bam", "gordon.bam", "BAM", { build: "GRCh37", depth: 29.4 }),
                makeFile("gordon-realign", "gordon_hs38.cram", "CRAM", {
                  build: "GRCh38",
                  status: "being_made",
                  job: "job-gordon-realign",
                }),
              ],
            },
            {
              id: "helen",
              name: "Helen McDonald",
              relationship: "mother",
              files: [
                makeFile("helen-cram", "helen.cram", "CRAM", {
                  build: "GRCh38",
                  depth: 31.0,
                  readiness: { coordinate_sorted: true, index: "missing" },
                }),
                makeFile("helen-vcf", "helen_rare.vcf.gz", "VCF", {
                  build: "GRCh38",
                  readiness: { index: "missing" },
                }),
              ],
            },
            {
              id: "alex",
              name: "Alex Moreno",
              files: [makeFile("alex-gvcf", "alex.g.vcf.gz", "gVCF", { build: "T2T", size_bytes: 600_000_000 })],
            },
            {
              id: "clara",
              name: "Clara Chen",
              relationship: "sister",
              files: [
                makeFile("clara-fq1", "clara_1.fastq.gz", "FASTQ"),
                makeFile("clara-fq2", "clara_2.fastq.gz", "FASTQ"),
              ],
            },
            {
              id: "sam",
              name: "Sam Patel",
              files: [],
            },
          ],
          unassigned: [
            makeFile("u1", "incoming_mystery.vcf.gz", "VCF", {
              build: "GRCh38",
              selection: { root: "r1", path: "incoming_mystery.vcf.gz", file_version: "v1" },
            }),
          ],
          unlisted: [makeFile("ul1", "archived_old.bam", "BAM", { build: "GRCh37" })],
        },
      })
    );
    await page.route("**/v1/disks", (route) =>
      route.fulfill({
        json: {
          disks: [
            { id: "d1", name: "Genomes", free_bytes: 420_000_000_000, reserved_bytes: 0, known_reserved_bytes: 0 },
          ],
        },
      })
    );
    await page.route("**/api/next/jobs?detail=1*", (route) =>
      route.fulfill({
        json: {
          jobs: [
            {
              id: "job-gordon-realign",
              op: "reads/realign",
              status: "running",
              created: "2026-12-06T09:00:00Z",
              started: "2026-12-06T09:01:00Z",
              inputs: { paths: ["/fixture/gordon.bam"] },
              progress: { stage: "align", fraction: 0.64, fraction_scope: "job", eta_s: 900 },
            },
            {
              id: "job-alex-failed",
              op: "call/small",
              status: "failed",
              created: "2026-12-06T08:00:00Z",
              started: "2026-12-06T08:01:00Z",
              finished: "2026-12-06T08:02:00Z",
              inputs: { paths: ["/fixture/alex.g.vcf.gz"] },
            },
          ],
        },
      })
    );

    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    const library = page.getByRole("table", { name: "Library", exact: true });
    await library.getByRole("link", { name: "Ada Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name

    // One row per person; individual person filenames are not listed in the summary table.
    assert.equal(await library.locator("tbody tr").count(), 6);
    assert.equal(await library.getByText("ada_wgs.cram", { exact: true }).count(), 0); // locator-guard: dynamic — fixture filename
    assert.equal(await library.getByText("helen_rare.vcf.gz", { exact: true }).count(), 0); // locator-guard: dynamic — fixture filename

    const adaRow = library
      .getByRole("row")
      .filter({ has: page.getByRole("link", { name: "Ada Lovelace", exact: true }) }); // locator-guard: dynamic — fixture person name
    await adaRow.getByText("2 CRAM · 1 VCF · 3 FASTQ · 1 microarray", { exact: true }).waitFor(); // locator-guard: dynamic — composed fixture counts
    await adaRow.getByText("GRCh38 · GRCh37", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived reference label
    await adaRow.getByText("34.2×", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    await adaRow.getByText("Ready", { exact: true }).waitFor();

    const gordonRow = library
      .getByRole("row")
      .filter({ has: page.getByRole("link", { name: "Gordon McDonald", exact: true }) }); // locator-guard: dynamic — fixture person name
    await gordonRow.getByRole("progressbar", { name: "Job progress" }).waitFor();
    await gordonRow.getByText("29.4×", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    const gordonJobStyle = await gordonRow.locator("a.job-mini").evaluate((element) => {
      const style = globalThis.getComputedStyle(element);
      return { minWidth: style.minWidth, flexGrow: style.flexGrow };
    });
    assert.deepEqual(gordonJobStyle, { minWidth: "0px", flexGrow: "1" });

    const helenRow = library
      .getByRole("row")
      .filter({ has: page.getByRole("link", { name: "Helen McDonald", exact: true }) }); // locator-guard: dynamic — fixture person name
    await helenRow.getByText("2 files need a fix", { exact: true }).waitFor();
    await helenRow.getByRole("button", { name: "Fix 2 quick ones", exact: true }).waitFor();

    const alexRow = library
      .getByRole("row")
      .filter({ has: page.getByRole("link", { name: "Alex Moreno", exact: true }) }); // locator-guard: dynamic — fixture person name
    await alexRow.getByText("1 gVCF", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    await alexRow.getByText("T2T CHM13", { exact: true }).waitFor();

    // Library inventory and quick fixes remain; batch analysis belongs in Tasks.
    await page
      .getByRole("region", { name: "Not assigned", exact: true })
      .getByText("incoming_mystery.vcf.gz", { exact: true }) // locator-guard: dynamic — fixture filename
      .waitFor();
    await page.getByText("Unlisted files (1)", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived count
    assert.equal(await page.locator("section.batch-analysis").count(), 0);
    await page.locator(".library-notice").getByRole("button", { name: "Fix 2 quick ones" }).waitFor();
    await assertMainFits(page);

    // Desktop screenshots (light + dark).
    await mkdir(shotsDir, { recursive: true });
    await page.screenshot({ path: `${shotsDir}/library-desktop-light-${browserName}.png`, animations: "disabled" });
    await page.emulateMedia({ colorScheme: "dark" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await page.screenshot({ path: `${shotsDir}/library-desktop-dark-${browserName}.png`, animations: "disabled" });
    await page.emulateMedia({ colorScheme: "light" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "light");

    // Search and status filter work across person metadata and filenames.
    const statusSelect = page.getByLabel("Show", { exact: true });
    await statusSelect.selectOption("attention");
    assert.equal(await library.locator("tbody tr").count(), 2);
    await statusSelect.selectOption("running");
    assert.equal(await library.locator("tbody tr").count(), 1);
    await library.getByRole("link", { name: "Gordon McDonald", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    await statusSelect.selectOption("all");

    const filterInput = page.getByRole("searchbox", { name: "Filter people or files", exact: true });
    await filterInput.fill("helen_rare");
    assert.equal(await library.locator("tbody tr").count(), 1);
    await library.getByRole("link", { name: "Helen McDonald", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    await filterInput.fill("no-such-person");
    await page.getByText("No people or files match this filter.", { exact: true }).waitFor();
    await page.getByRole("button", { name: "Clear filters", exact: true }).click();
    assert.equal(await library.locator("tbody tr").count(), 6);

    // Secondary All files view shows full file rows; switching back restores one row per person.
    await page.getByText("All files", { exact: true }).click();
    await library.getByText("ada_wgs.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    await page.getByText("People", { exact: true }).click();
    assert.equal(await library.locator("tbody tr").count(), 6);

    // Narrow viewports (320px, 390px, 402px): repair notice keeps readable text width and wraps actions cleanly below.
    for (const width of [320, 402, 390]) {
      await page.setViewportSize({ width, height: 844 });
      await assertMainFits(page);
      const notice = page.locator(".library-notice").filter({ hasText: "Review fix" }).first();
      const noticeText = await notice.locator(":scope > div:not(.library-notice-actions)").first().boundingBox();
      const noticeTitle = await notice.locator("strong").boundingBox();
      const noticeBody = await notice.locator("span").first().boundingBox();
      const noticeActions = await notice.locator(".library-notice-actions").boundingBox();
      assert.ok(
        noticeText && noticeText.width >= 200,
        `Notice text column squished at ${width}px: ${noticeText?.width}`
      );
      assert.ok(
        noticeTitle && noticeTitle.height <= 48,
        `Notice heading wrapped vertically at ${width}px: ${noticeTitle?.height}`
      );
      assert.ok(
        noticeBody && noticeBody.height <= 96,
        `Notice body wrapped too tall at ${width}px: ${noticeBody?.height}`
      );
      assert.ok(
        noticeActions && noticeActions.y >= noticeText.y + noticeText.height - 2,
        `Notice actions should wrap cleanly below text at ${width}px`
      );
    }
    const adaCardLink = library.getByRole("link", { name: "Ada Lovelace", exact: true }); // locator-guard: dynamic — fixture person name
    assert.ok((await adaCardLink.boundingBox()).height >= 44, "Person card link needs a 44px tap target");
    await page.locator(".library-toolbar").scrollIntoViewIfNeeded();
    await page.getByRole("main").evaluate((main) => {
      const toolbar = main.querySelector(".library-toolbar");
      if (toolbar) main.scrollTop = Math.max(0, toolbar.offsetTop - 12);
    });
    await page.screenshot({ path: `${shotsDir}/library-narrow-light-${browserName}.png`, animations: "disabled" });
    await page.emulateMedia({ colorScheme: "dark" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await page.screenshot({ path: `${shotsDir}/library-narrow-dark-${browserName}.png`, animations: "disabled" });

    // Clicking a person row opens their page with the full file list.
    await page.setViewportSize({ width: 1440, height: 900 });
    await adaRow.getByText("34.2×", { exact: true }).click(); // locator-guard: dynamic — formatted fixture measurement or count
    await page.getByRole("heading", { name: "Ada Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    await page.getByRole("listitem").getByText("ada_wgs.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  }
);

test(
  "#2189: Library keeps running+attention badges, atomic step progress, and running file inputs in All files",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await openBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
      const realFetch = globalThis.fetch.bind(globalThis);
      globalThis.fetch = (input, init) => {
        const target = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
        if (target.endsWith("/api/next/jobs/events")) {
          const encoder = new globalThis.TextEncoder();
          const body = new globalThis.ReadableStream({
            start(controller) {
              globalThis.sendLibraryProgress = () =>
                controller.enqueue(
                  encoder.encode(
                    'id: 1\nevent: progress\ndata: {"job_id":"job-gordon-realign","stage":"sort","fraction":0.9,"fraction_scope":"step"}\n\n'
                  )
                );
              init?.signal?.addEventListener("abort", () => {
                try {
                  controller.close();
                } catch {
                  // Already closed.
                }
              });
            },
          });
          return Promise.resolve(
            new globalThis.Response(body, { status: 200, headers: { "content-type": "text/event-stream" } })
          );
        }
        return realFetch(input, init);
      };
    });
    const makeFile = (id, name, kind, extra = {}) => ({
      id,
      name,
      kind,
      location: `/fixture/${name}`,
      size_bytes: 1_000_000_000,
      status: "ready",
      readiness: { coordinate_sorted: true, index: "present" },
      ...extra,
    });
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({
        json: {
          version: "fixture-2189-edge",
          people: [
            {
              id: "gordon",
              name: "Gordon McDonald",
              files: [
                makeFile("gordon-bam", "gordon.bam", "BAM", { build: "GRCh37", depth: 0 }),
                makeFile("gordon-realign", "gordon_hs38.cram", "CRAM", {
                  build: "GRCh38",
                  status: "being_made",
                  job: "job-gordon-realign",
                }),
              ],
            },
            {
              id: "ada",
              name: "Ada Lovelace",
              files: [makeFile("ada-bam", "ada.bam", "BAM", { build: "GRCh38", depth: 30 })],
            },
          ],
          unassigned: [makeFile("u-bam", "incoming.bam", "BAM", { build: "GRCh38" })],
          unlisted: [],
        },
      })
    );
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/api/next/jobs?detail=1*", (route) =>
      route.fulfill({
        json: {
          jobs: [
            {
              id: "job-gordon-realign",
              op: "reads/realign",
              status: "running",
              created: "2026-12-06T09:00:00Z",
              started: "2026-12-06T09:01:00Z",
              inputs: { paths: ["/fixture/gordon.bam"] },
              progress: { stage: "align", fraction: 0.5, fraction_scope: "job", eta_s: 600 },
            },
            {
              id: "job-gordon-failed",
              op: "call/small",
              status: "failed",
              created: "2026-12-06T08:00:00Z",
              started: "2026-12-06T08:01:00Z",
              finished: "2026-12-06T08:02:00Z",
              inputs: { paths: ["/fixture/gordon.bam"] },
            },
            {
              id: "job-ada-cov",
              op: "qc/coverage",
              status: "running",
              created: "2026-12-06T09:02:00Z",
              started: "2026-12-06T09:02:10Z",
              inputs: { paths: ["/fixture/ada.bam"] },
            },
            {
              id: "job-unassigned-idx",
              op: "reads/index",
              status: "running",
              created: "2026-12-06T09:03:00Z",
              started: "2026-12-06T09:03:10Z",
              inputs: { paths: ["/fixture/incoming.bam"] },
            },
          ],
        },
      })
    );
    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    const library = page.getByRole("table", { name: "Library", exact: true });
    const gordonRow = library
      .getByRole("row")
      .filter({ has: page.getByRole("link", { name: "Gordon McDonald", exact: true }) }); // locator-guard: dynamic — fixture person name
    await gordonRow.waitFor();

    // Depth 0 on an alignment renders as 0×, not unknown.
    await gordonRow.getByText("0×", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count

    // Gordon keeps both the running progress link and the failed-job attention badge/link.
    await gordonRow.getByText("Job needs attention", { exact: true }).waitFor();
    await gordonRow.getByRole("link", { name: /Realign Gordon McDonald/ }).waitFor();
    await gordonRow.getByRole("link", { name: /Variant calling for Gordon McDonald/ }).waitFor();

    // Step-scoped 90% SSE event replaces the job-scoped snapshot atomically: indeterminate bar, no 90% or stale ETA.
    const progressBar = gordonRow.getByRole("progressbar", { name: "Job progress" });
    await page.waitForFunction(() => typeof globalThis.sendLibraryProgress === "function");
    await page.evaluate(() => globalThis.sendLibraryProgress());
    await gordonRow.locator('progress[aria-label="Job progress"]:not([value])').waitFor();
    assert.equal(await progressBar.getAttribute("value"), null);
    const gordonText = await gordonRow.textContent();
    assert.doesNotMatch(gordonText ?? "", /90%/);
    assert.doesNotMatch(gordonText ?? "", /10 min left/);

    // Gordon appears in both Needs attention and Running filters.
    const statusSelect = page.getByLabel("Show", { exact: true });
    await statusSelect.selectOption("attention");
    assert.equal(await library.locator("tbody tr").count(), 1);
    await library.getByRole("link", { name: "Gordon McDonald", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name

    // Needs attention in All files keeps Gordon's group and failed-job link, and still applies search.
    await page.getByText("All files", { exact: true }).click();
    await library.getByRole("link", { name: "Gordon McDonald", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    await library.getByRole("link", { name: /Variant calling for Gordon McDonald/ }).waitFor();
    const filterInput = page.getByRole("searchbox", { name: "Filter people or files", exact: true });
    await filterInput.fill("Ada");
    await page.getByText("No people or files match this filter.", { exact: true }).waitFor();
    await filterInput.fill("Gordon");
    await library.getByRole("link", { name: /Variant calling for Gordon McDonald/ }).waitFor();
    await filterInput.fill("");

    // Running filter in All files keeps ready inputs (coverage) and unassigned running inputs.
    await page.getByText("People", { exact: true }).click();
    await statusSelect.selectOption("running");
    assert.equal(await library.locator("tbody tr").count(), 2);
    await page.getByText("All files", { exact: true }).click();
    await library.locator("bdi.filename", { hasText: "ada.bam" }).waitFor();
    await library.locator("bdi.filename", { hasText: "gordon.bam" }).waitFor();
    await page
      .getByRole("region", { name: "Not assigned", exact: true })
      .locator("bdi.filename", { hasText: "incoming.bam" })
      .waitFor();
  }
);

test("#2192: sidebar, Library rows, and person tasks render finalized icons", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await (await openBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  const adaId = "1".repeat(32);
  const vcfPersonId = "2".repeat(32);
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: {
        version: "icons",
        people: [
          {
            id: adaId,
            name: "Ada Lovelace",
            sex_evidence: { value: "Female", method: "declared", declared: true, confidence: "high" },
            files: [
              {
                id: "a".repeat(64),
                name: "ada.cram",
                location: "/fixture/ada.cram",
                kind: "CRAM",
                size_bytes: 1_000_000_000,
                status: "ready",
                build: "GRCh38",
                sex_evidence: { value: "Female", method: "declared", declared: true, confidence: "high" },
              },
              {
                id: "b".repeat(64),
                name: "ada.vcf.gz",
                location: "/fixture/ada.vcf.gz",
                kind: "VCF",
                size_bytes: 100_000_000,
                status: "ready",
                build: "GRCh38",
              },
              {
                id: "c".repeat(64),
                name: "ada-kit.txt",
                location: "/fixture/ada-kit.txt",
                kind: "RAW",
                size_bytes: 15_000_000,
                status: "ready",
                build: "GRCh37",
              },
              {
                id: "7".repeat(64),
                name: "ada.cfa.gz",
                location: "/fixture/ada.cfa.gz",
                kind: "CFASTA",
                size_bytes: 50_000_000,
                status: "ready",
                build: "GRCh38",
              },
              {
                id: "8".repeat(64),
                name: "ada_chrM.hfna.gz",
                location: "/fixture/ada_chrM.hfna.gz",
                kind: "HFASTA",
                size_bytes: 8_000,
                status: "ready",
                build: "GRCh38",
              },
              {
                id: "d".repeat(64),
                name: "ada_R1.fastq.gz",
                location: "/fixture/ada_R1.fastq.gz",
                kind: "FASTQ",
                size_bytes: 500_000_000,
                status: "ready",
              },
            ],
          },
          {
            id: vcfPersonId,
            name: "Charles Babbage",
            files: [
              {
                id: "e".repeat(64),
                name: "charles.vcf.gz",
                location: "/fixture/charles.vcf.gz",
                kind: "VCF",
                size_bytes: 90_000_000,
                status: "ready",
                build: "GRCh38",
              },
            ],
          },
        ],
        unassigned: [
          {
            id: "f".repeat(64),
            name: "incoming.bam",
            location: "/fixture/incoming.bam",
            kind: "BAM",
            size_bytes: 800_000_000,
            status: "ready",
            selection: { root: "/fixture", path: "/fixture/incoming.bam", file_version: "1" },
          },
        ],
      },
    })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/v1/results**", (route) => route.fulfill({ json: { results: [] } }));

  await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
  const nav = page.getByRole("navigation", { name: "WGS Extract", exact: true });
  await nav.waitFor();

  // Sidebar icons: WGSE reference-genome, Lucide Database, ListTodo (Jobs), Package (Installed programs), Bug (Report issue).
  assert.equal(
    await nav
      .getByRole("link", { name: "Jobs", exact: true })
      .locator('svg.lucide-list-todo[aria-hidden="true"]')
      .count(),
    1
  );
  assert.equal(
    await nav
      .getByRole("link", { name: "Installed programs", exact: true })
      .locator('svg.lucide-package[aria-hidden="true"]')
      .count(),
    1
  );
  assert.equal(
    await nav
      .getByRole("link", { name: "Reference genomes", exact: true })
      .locator('svg[data-wgse-icon="reference-genome"][aria-hidden="true"]')
      .count(),
    1
  );
  assert.equal(
    await nav
      .getByRole("link", { name: "Reference data", exact: true })
      .locator('svg.lucide-database[aria-hidden="true"]')
      .count(),
    1
  );
  assert.equal(
    await nav
      .getByRole("link", { name: "Report issue", exact: true })
      .locator('svg.lucide-bug[aria-hidden="true"]')
      .count(),
    1
  );
  assert.equal(await nav.locator('a[href="/next/phone"]').count(), 0);
  assert.equal(await nav.locator("svg.lucide-server").count(), 0);
  assert.equal(await nav.locator("svg.lucide-terminal").count(), 0);
  assert.equal(await nav.locator("svg.lucide-wrench").count(), 0);
  const navIconWidths = await nav
    .locator("a.nav svg, button.nav svg")
    .evaluateAll((svgs) => svgs.map((svg) => svg.getAttribute("width")));
  assert.ok(navIconWidths.length > 0);
  assert.deepEqual([...new Set(navIconWidths)], ["18"]);

  // Person avatars stay initials rather than person-genome icons.
  assert.equal(await nav.locator(".avatar svg").count(), 0);

  // Library All files rows and unassigned "Choose person" action.
  await page.getByText("All files", { exact: true }).click();
  const fileRow = (name) => page.locator(".file-row").filter({ has: page.locator("bdi.filename", { hasText: name }) });
  await fileRow("ada.cram").locator('svg[data-wgse-icon="genome"][aria-hidden="true"]').waitFor();
  await fileRow("ada.vcf.gz").locator('svg[data-wgse-icon="vcf"][aria-hidden="true"]').waitFor();
  await fileRow("ada-kit.txt").locator('svg[data-wgse-icon="microarray"][aria-hidden="true"]').waitFor();
  await fileRow("ada_R1.fastq.gz").locator('svg[data-wgse-icon="fastq"][aria-hidden="true"]').waitFor();
  // #2780: diploid and haploid consensus must render distinct members of the rail family.
  await fileRow("ada.cfa.gz").locator('svg[data-wgse-icon="cfasta"][aria-hidden="true"]').waitFor();
  await fileRow("ada_chrM.hfna.gz").locator('svg[data-wgse-icon="hfasta"][aria-hidden="true"]').waitFor();
  assert.equal(await fileRow("ada_chrM.hfna.gz").locator('svg[data-wgse-icon="cfasta"]').count(), 0);
  await mkdir(output, { recursive: true });
  for (const theme of ["light", "dark"]) {
    await page.evaluate((value) => {
      document.documentElement.dataset.theme = value;
    }, theme);
    await page.screenshot({ path: `${output}/file-type-icons-${theme}.png`, animations: "disabled" });
  }
  await page.evaluate(() => {
    document.documentElement.dataset.theme = "light";
  });

  const unassigned = page.getByRole("region", { name: "Not assigned", exact: true });
  await unassigned
    .getByRole("link", { name: "Choose a person", exact: true })
    .locator('svg[data-wgse-icon="person-genome"][aria-hidden="true"]')
    .waitFor();
  assert.equal(await page.locator("svg.lucide-user").count(), 0);

  // Person page short task list (alignment + female sex -> microarray, vcf, coverage, ancestry, y-chromosome, mtdna).
  await page.goto(`${url}/next/people/${slugFor(adaId)}`, { waitUntil: "domcontentloaded" });
  const tasks = page.locator(".person-section");
  await tasks.locator(".person-options").first().waitFor();
  for (const icon of ["microarray", "vcf", "coverage", "ancestry", "y-chromosome", "mtdna"]) {
    assert.ok(
      (await tasks.locator(`svg[data-wgse-icon="${icon}"][aria-hidden="true"]`).count()) >= 1,
      `Person tasks should render ${icon}`
    );
  }
  assert.equal(
    await fileRow("ada.cram").locator('button svg[data-wgse-icon="coverage"][aria-hidden="true"]').count(),
    1
  );

  // VCF-only person renders the cfasta icon for "Generate cFASTA".
  await page.goto(`${url}/next/people/${slugFor(vcfPersonId)}`, { waitUntil: "domcontentloaded" });
  await page.locator('.person-options svg[data-wgse-icon="cfasta"][aria-hidden="true"]').waitFor();

  // Verify icons stay consistent in dark theme too (currentColor, SVG namespace, non-zero size).
  await page.evaluate(() => {
    document.documentElement.dataset.theme = "dark";
  });
  const darkCheck = await page.evaluate(() => {
    const icons = [...document.querySelectorAll("svg[data-wgse-icon]")];
    return icons.map((svg) => {
      const box = svg.getBoundingClientRect();
      return {
        name: svg.getAttribute("data-wgse-icon"),
        hidden: svg.getAttribute("aria-hidden"),
        stroke: svg.getAttribute("stroke"),
        size: Number(svg.getAttribute("width")),
        primitives: svg.querySelectorAll("path, rect, circle, ellipse").length,
        visible: box.width >= 16 && box.height >= 16,
      };
    });
  });
  assert.ok(darkCheck.length > 0);
  for (const item of darkCheck) {
    assert.equal(item.hidden, "true", `${item.name} must be aria-hidden`);
    assert.equal(item.stroke, "currentColor", `${item.name} must use currentColor`);
    assert.ok(item.size >= 16 && item.size <= 20, `${item.name} size ${item.size} outside 16–20px`);
    assert.ok(item.primitives > 0, `${item.name} missing SVG primitives`);
    assert.equal(item.visible, true, `${item.name} rendered box too small`);
  }

  assert.equal(await page.locator("svg.lucide-server").count(), 0);
  await assertMainFits(page);
});

test("#2991: Add files immediately explains a successful registration omitted from an incomplete list", async (t) => {
  const { url } = await sharedRealEditsPreview(t, { batch: true });
  const browser = await openBrowser(t);
  const page = await browser.newPage();
  let registered = false;
  await page.route("**/v1/library/register", async (route) => {
    const response = await route.fetch();
    registered = response.ok();
    await route.fulfill({ response });
  });
  await page.route("**/v1/library?include_unlisted=1", async (route) => {
    const response = await route.fetch();
    const json = await response.json();
    if (registered) {
      json.truncated = true;
      json.people = json.people.map((person) => ({ ...person, files: [] }));
      json.unassigned = [];
    }
    await route.fulfill({ response, json });
  });
  await page.goto(`${url}/next/`);
  await page.locator("main").getByRole("link", { name: "Add files" }).click();
  await page.getByRole("button", { name: "Choose a folder", exact: true }).click();
  await page.getByRole("button", { name: "Fixture folder" }).click(); // locator-guard: dynamic — synthetic directory
  await page.getByRole("button", { name: "Select files in this folder" }).click();
  await page.getByRole("button", { name: "Review files" }).click();
  const row = (name) => page.getByRole("listitem").filter({ hasText: name });
  await row("new.vcf").getByLabel("Whose is it?").selectOption(personId);
  for (const name of ["more.vcf", "skip.fq"])
    await row(name).getByLabel("Whose is it?").selectOption({ label: "Skip this file" });
  await page.getByRole("button", { name: "Add file", exact: true }).click();
  const notice = row("new.vcf").getByRole("status");
  await notice.waitFor();
  assert.equal(
    await notice.textContent(),
    "This file was added, but it isn’t in this incomplete list. The file itself is safe and can still be opened directly in a tool."
  );
});
