import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { randomBytes } from "node:crypto";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdir, unlink, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
import { withPausedPollClock } from "./poll-clock.mjs";

const output = fileURLToPath(new URL("../../../out/w5c/", import.meta.url));

const guidedPreviewArgs = ["--mock-speed", "10", "--mock-guided"];

async function openPage(t) {
  const browser = await launchBrowser(t);
  return browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
}

async function advancePoll(page, getCount, expectedIntervalMs, urlPattern) {
  const before = getCount();
  const maxBudgetMs = expectedIntervalMs + Math.min(1_000, expectedIntervalMs);
  const response = urlPattern ? page.waitForResponse(urlPattern, { timeout: 5_000 }) : null;
  try {
    await withPausedPollClock(page, maxBudgetMs, async (advanced) => {
      while (getCount() === before && advanced < maxBudgetMs) {
        await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
        if (getCount() > before) break;
        const step = Math.min(500, maxBudgetMs - advanced);
        await page.clock.fastForward(step);
        advanced += step;
      }
      // Fake time drives the timer, not real request/response delivery.
      // Let the armed response wait finish before checking the route counter.
      if (response) await response;
      assert.ok(getCount() > before, `Expected poll within ${maxBudgetMs}ms of fake time`);
    });
  } catch (error) {
    void response?.catch(() => undefined);
    throw error;
  }
}

test(
  "conversion preflight rechecks the chosen format and destination before enabling the run",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, guidedPreviewArgs);
    const page = await openPage(t);
    await page.clock.install();
    const checks = [];
    await page.route(`${url}/v1/estimate`, async (route) => {
      const body = route.request().postDataJSON();
      checks.push(body);
      const errors = [
        ["/elsewhere/", 403, "Output is outside allowed folders"],
        ["/invalid/", 400, "The selected settings are invalid"],
        ["/unavailable/", 503, "Internal service detail"],
      ];
      const failure = errors.find(([folder]) => body.params.outdir?.startsWith(folder));
      if (failure) return route.fulfill({ status: failure[1], json: { error: { message: failure[2] } } });
      const blocked = body.params.outdir?.startsWith("/blocked/");
      await route.fulfill({
        json: {
          ready: !blocked,
          diagnostics: blocked
            ? [
                {
                  code: "index_missing",
                  message: "No usable index.",
                  repair_op: "reads/index",
                  path: body.params.input,
                },
              ]
            : [],
          output_bytes:
            body.op === "reads/convert" && body.params.to === "cram"
              ? 3500
              : body.op === "reads/sort"
                ? 5200
                : body.op === "reads/convert" && body.params.to === "fastq"
                  ? 7900
                  : null,
          temp_bytes: null,
          wall_time_class: body.op === "reads/convert" && body.params.to === "fastq" ? "under_hour" : null,
          disk: [{ paths: [], estimated_bytes: 2000, available_bytes: 9000 }],
        },
      });
    });
    await page.goto(`${url}/next/task/convert`);
    await page.getByRole("textbox", { name: "From", exact: true }).fill("/data/fixture.bam");
    await page.clock.fastForward(250);
    const action = page.getByRole("region", { name: "Conversion action" });
    const formats = page.getByRole("group", { name: "Convert to" });
    const defaultFormat = formats.getByRole("radio", { name: /^CRAM.*3\.5 kB/ });
    await defaultFormat.waitFor();
    assert.equal(await defaultFormat.isChecked(), true);
    await action.getByRole("button", { name: "Convert", exact: true }).click({ trial: true });
    await formats.getByRole("radio", { name: /^BAM.*5\.2 kB/ }).waitFor();
    await formats.getByRole("radio", { name: /^FASTQ.*7\.9 kB.*Under an hour/ }).waitFor();
    assert.equal(await formats.getByText(/Unknown|Select to estimate/i).count(), 0);
    await action.getByText(/Output: 3\.5 kB.*Disk 9 kB available · 2 kB needed/).waitFor();
    assert.equal(await action.locator(".estimate-summary").count(), 1);
    assert.equal(await action.getByText(/Unknown|0 bytes|Recheck estimate/i).count(), 0);
    assert.equal(await page.getByRole("radio", { name: /Subset reads/ }).isVisible(), false);
    await page.getByText("All options", { exact: true }).click();
    const versions = page.getByRole("group", { name: "CRAM version" });
    const estimate = page.waitForRequest(
      (request) => request.url().endsWith("/v1/estimate") && request.postDataJSON().params.cram_version === "2.1"
    );
    await versions.getByRole("radio", { name: "Default" }).press("ArrowRight");
    assert.equal(await versions.getByRole("radio", { name: "2.1" }).isChecked(), true);
    await page.clock.fastForward(250);
    await estimate;
    await page.getByRole("radio", { name: /Subset reads/ }).check();
    await page.clock.fastForward(250);
    await action.getByText("Disk 9 kB available · 2 kB needed", { exact: true }).waitFor();
    assert.equal(await action.locator(".estimate-summary").count(), 1);
    assert.equal(await action.getByText(/Output:|Temporary space:|Time:|Unknown|Recheck estimate/i).count(), 0);
    const convert = page.getByRole("button", { name: "Convert", exact: true });
    await page.getByLabel("Save under").fill("/blocked");
    await page.clock.fastForward(250);
    await page.getByRole("list", { name: "Check results" }).getByRole("link", { name: "Open index repair" }).waitFor();
    assert.equal(await action.getByText("No usable index.").count(), 0); // locator-guard: dynamic — mocked diagnostic or log line
    await action.getByText("New folder under /blocked.").waitFor();
    assert.equal(await convert.isDisabled(), true);
    await page.getByLabel("Save under").fill("/elsewhere");
    assert.equal(await convert.isDisabled(), true);
    await page.clock.fastForward(250);
    await page.getByText("Output is outside allowed folders").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(await convert.isDisabled(), true);
    await page.getByLabel("Save under").fill("/invalid");
    await page.clock.fastForward(250);
    await page.getByText("The selected settings are invalid").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(await convert.isDisabled(), true);
    await page.getByLabel("Save under").fill("/unavailable");
    await page.clock.fastForward(250);
    await page.getByText("Time and space estimate unavailable.").waitFor();
    assert.equal(await page.getByText("Internal service detail").count(), 0); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(
      checks.find((body) => body.op === "reads/subset" && body.params.outdir?.startsWith("/unavailable/"))?.params
        .network,
      "off"
    );
    await page.getByText("All options", { exact: true }).click();
    await page.getByRole("textbox", { name: "From", exact: true }).focus();
    await page.keyboard.press("Tab");
    assert.equal(await formats.evaluate((group) => group.contains(document.activeElement)), true);
    await page.keyboard.press("Space");
    assert.ok(await formats.getByRole("radio", { checked: true }).count());
  }
);

test(
  "guided Convert submits a subset in a separate folder and only shows the job beside the submitted task",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, guidedPreviewArgs);
    const page = await openPage(t);
    const source = page.getByRole("textbox", { name: "From", exact: true });
    const outbound = [];
    page.on("request", (request) => {
      if (!request.url().startsWith(`${url}/`)) outbound.push(request.url());
    });

    const library = await (await fetch(`${url}/v1/library`)).json();
    const person = library.people.find((person) =>
      person.files.find((file) => file.tag === "BAM" && file.status === "ready")
    );
    await page.goto(`${url}/next/people/${slugFor(person.id)}`);
    await page.getByRole("link", { name: "Convert", exact: true }).click();
    await page.getByRole("heading", { name: `Convert ${person.name}’s BAM` }).waitFor();
    await page
      .getByRole("region", { name: "Source file" })
      .getByText(person.files.find((file) => file.tag === "BAM").name, { exact: true })
      .waitFor();
    await page.getByRole("radio", { name: /^CRAM/ }).check();
    const run = page.getByRole("button", { name: "Convert", exact: true });
    await run.waitFor();
    await page.waitForFunction(() =>
      Array.from(document.querySelectorAll("button")).some(
        (button) => button.textContent.trim() === "Convert" && !button.disabled
      )
    );
    await mkdir(output, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: theme });
      await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
      await page.screenshot({ path: `${output}/convert-${theme}.png`, animations: "disabled" });
    }

    await page.getByRole("link", { name: "Use a different file" }).click();
    await source.fill("/data/fixture.bam");
    await page.getByText("All options", { exact: true }).click();
    await page.getByRole("radio", { name: /Subset reads/ }).check();
    await page.getByLabel("Save under").fill("/chosen");
    const percent = page.getByLabel("Reads to keep (%)");
    await percent.fill("100");
    assert.equal(await run.isDisabled(), true);
    await percent.fill("25");
    await page.getByText(/A subset leaves reads out by design/).waitFor();
    assert.equal(await page.getByRole("button", { name: /delete|trash|remove/i }).count(), 0);
    const endpoint = `${url}/v1/ops/reads/subset`;
    await page.route(endpoint, async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      await route.fulfill({ status: 409, json: { error: { code: "workspace_busy" } } });
    });
    await run.click();
    await page.getByText(/Your files folder is busy/).waitFor();
    await page.unroute(endpoint);
    let firstId;
    await page.route(endpoint, async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      firstId = route.request().headers()["x-wgse-job-id"];
      await route.abort();
    });
    await run.click();
    let blockRetryEstimate = true;
    const estimateEndpoint = `${url}/v1/estimate`;
    await page.route(estimateEndpoint, (route) =>
      blockRetryEstimate
        ? route.fulfill({
            json: {
              ready: false,
              diagnostics: [
                {
                  code: "index_missing",
                  message: "No usable index.",
                  repair_op: "reads/index",
                  path: "/data/fixture.bam",
                },
              ],
            },
          })
        : route.continue()
    );
    const checkSubmission = page.getByRole("button", { name: "Check submission" });
    await checkSubmission.click();
    await page.getByText(/No job was found with this ID/).waitFor();
    const retryButton = page.getByRole("button", { name: "Retry this submission" });
    await page.getByRole("link", { name: "Open index repair" }).waitFor();
    assert.equal(await retryButton.isDisabled(), true);
    assert.equal(await checkSubmission.isDisabled(), false);
    blockRetryEstimate = false;
    await checkSubmission.click();
    await retryButton.and(page.locator(":enabled")).waitFor();
    await page.unroute(estimateEndpoint);
    await page.unroute(endpoint);
    let receipt;
    await page.route(endpoint, async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      const response = await route.fetch();
      receipt = { ok: response.ok(), body: await response.json(), request: route.request() };
      await route.abort();
    });
    await retryButton.click();
    await checkSubmission.click();
    const viewJob = page.getByRole("link", { name: "View job" });
    await viewJob.waitFor();
    assert.equal(receipt.ok, true, JSON.stringify(receipt.body));
    const { outdir, ...params } = receipt.request.postDataJSON();
    assert.deepEqual(params, { input: "/data/fixture.bam", fraction: 0.25, network: "off" });
    const requestId = receipt.request.headers()["x-wgse-job-id"];
    assert.equal(requestId, firstId);
    assert.match(requestId, /^[a-f0-9-]{36}$/);
    assert.equal(outdir, `/chosen/convert-${requestId}`);
    const job = receipt.body;
    assert.equal(job.id, requestId);
    await source.fill("/data/fixture.cram");
    await page.getByRole("radio", { name: /^BAM / }).check();
    assert.equal(await viewJob.count(), 0);
    await source.fill("/data/fixture.bam");
    await page.getByRole("radio", { name: /Subset reads/ }).check();
    await viewJob.waitFor();
    assert.equal(await viewJob.getAttribute("href"), `/next/jobs/${job.id.slice(0, 8)}`);
    assert.equal(await run.isDisabled(), true);
    await viewJob.click();
    await page.getByRole("heading", { name: "Random read subset", exact: true }).waitFor();
    assert.ok(page.url().endsWith(`/next/jobs/${job.id.slice(0, 8)}`));
    await page.goBack();
    await page.getByRole("heading", { name: "Convert genome files" }).waitFor();
    await source.fill("/data/fixture.bam");
    await page.getByText("All options", { exact: true }).click();
    await page.getByRole("radio", { name: /Subset reads/ }).check();
    await viewJob.click();
    await page.reload();
    await page.getByRole("heading", { name: "Random read subset", exact: true }).waitFor();
    assert.deepEqual(outbound, []);
  }
);

test("a saved labelled uBAM conversion reopens from Convert and the person page", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await openPage(t);
  const input = "/data/Alice/reads.bam";
  const summary = {
    id: "labelled-ubam",
    op: "reads/convert",
    recipe_selector: "ubam",
    status: "succeeded",
    created: "2026-01-01",
  };
  const sorted = { id: "saved-sort", op: "reads/sort", status: "succeeded", created: "2026-01-01" };
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "alice",
            name: "Alice",
            files: [{ id: "reads", location: input, name: "reads.bam", kind: "BAM", size_bytes: 300, status: "ready" }],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [summary, sorted] } }));
  await page.route("**/v1/jobs?source=*", (route) =>
    route.fulfill({
      json: {
        jobs: new URL(route.request().url()).searchParams.get("source") === input ? [summary, sorted] : [],
      },
    })
  );
  await page.route(`**/v1/jobs/${summary.id}`, (route) =>
    route.fulfill({
      json: {
        ...summary,
        params: { to: "ubam", input, sample: "Alice" },
        result: { outputs: [{ path: "/data/Alice/WGSEv6/reads.unaligned.bam" }] },
      },
    })
  );
  await page.route(`**/v1/jobs/${sorted.id}`, (route) =>
    route.fulfill({
      json: {
        ...sorted,
        result: { outputs: [{ path: "/data/Alice/WGSEv6/reads.sorted.bam" }] },
      },
    })
  );

  await page.goto(`${url}/next/task/convert/${slugFor("alice")}/${slugFor("reads")}`);
  await page.reload();
  await page.getByText("All options", { exact: true }).click();
  await page.getByRole("radio", { name: /Unaligned BAM/ }).check();
  const saved = page.getByRole("link", { name: "View saved result" });
  await saved.waitFor();
  // #2907 C12: the disclosure retains its name; the inner heading identifies only the format.
  assert.equal(await page.getByRole("heading", { name: /^Saved conversion/ }).count(), 0);
  assert.equal(await page.getByRole("heading", { name: "Unaligned BAM", exact: true }).count(), 1);
  assert.equal(await saved.getAttribute("href"), `/next/jobs/${summary.id}`);
  assert.equal(await page.getByRole("button", { name: "Verify conversion" }).count(), 0);

  await page.goto(`${url}/next/people/${slugFor("alice")}`);
  const row = page.getByRole("row").filter({ hasText: "Unaligned BAM conversion" });
  await row.waitFor();
  assert.equal(await row.getByRole("link", { name: "View result" }).getAttribute("href"), `/next/jobs/${summary.id}`);
  const sortedRow = page.getByRole("row").filter({ hasText: "Sorted BAM conversion" });
  await sortedRow.waitFor();
  assert.equal(
    await sortedRow.getByRole("link", { name: "View result" }).getAttribute("href"),
    `/next/jobs/${sorted.id}`
  );
});

test("a saved FASTQ-to-uBAM result reopens after reloading Convert", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await openPage(t);
  const r1 = "/data/reads_R1.fq.gz";
  const summary = {
    id: "fastq-ubam",
    op: "reads/convert",
    recipe_selector: "ubam",
    status: "succeeded",
    created: "2026-01-01",
  };
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  await page.route("**/v1/jobs?source=*", (route) =>
    route.fulfill({
      json: { jobs: new URL(route.request().url()).searchParams.get("source") === r1 ? [summary] : [] },
    })
  );
  await page.route(`**/v1/jobs/${summary.id}`, (route) =>
    route.fulfill({
      json: {
        ...summary,
        params: { to: "ubam", r1, r2: "/data/reads_R2.fq.gz" },
        result: { outputs: [{ path: "/data/WGSEv6/reads.unaligned.bam" }] },
      },
    })
  );

  await page.goto(`${url}/next/task/convert`);
  await page.reload();
  await page.getByRole("textbox", { name: "From", exact: true }).fill(r1);
  const saved = page.getByRole("link", { name: "View saved result" });
  await saved.waitFor();
  assert.equal(await saved.getAttribute("href"), `/next/jobs/${summary.id}`);
  assert.equal(await page.getByRole("button", { name: "Verify conversion" }).count(), 0);
});

test("person-page Convert runs from assigned FASTQ and reopens the saved uBAM", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await openPage(t);
  const name = "reads_R1.fastq.bgz";
  const r1 = `/data/Alice/${name}`;
  const r2 = "/data/Alice/reads_R2.fastq.bgz";
  const outName = "reads.unaligned.bam";
  const op = "reads/convert";
  const outputDirectory = "/results";
  let job;
  let submitted;
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, values: { output_directory: outputDirectory } } })
  );
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "alice",
            name: "Alice",
            files: [{ id: "reads", location: r1, name, kind: "FASTQ", size_bytes: 300, status: "ready" }],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
  await page.route(`**/v1/ops/${op}`, async (route) => {
    const request = route.request();
    if (request.method() === "GET") {
      const path = { type: "string", format: "path" };
      return route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op,
          params: { properties: { r1: path, r2: path } },
        },
      });
    }
    const id = request.headers()["x-wgse-job-id"];
    submitted = request.postDataJSON();
    const outdir = `${outputDirectory}/convert-${id}`;
    job = {
      id,
      op,
      recipe_selector: "ubam",
      status: "succeeded",
      created: "2026-01-01",
      params: { ...submitted, outdir },
      result: { outputs: [{ path: `${outdir}/${outName}` }] },
    };
    await route.fulfill({ status: 202, json: { id } });
  });
  await page.route("**/v1/jobs/*", (route) =>
    job && route.request().url().endsWith(`/jobs/${job.id}`) ? route.fulfill({ json: job }) : route.continue()
  );
  await page.route("**/v1/jobs?source=*", (route) => {
    const source = new URL(route.request().url()).searchParams.get("source");
    const jobs = job && [job.params.r1, job.params.r2].includes(source) ? [job] : [];
    return route.fulfill({ json: { jobs } });
  });

  await page.goto(`${url}/next/people/${slugFor("alice")}`);
  const link = page.getByRole("complementary").getByRole("link", { name: "Convert", exact: true });
  await link.click();
  await page.waitForURL(new RegExp(`/next/task/convert/[^/]*${slugFor("alice")}/[^/]*${slugFor("reads")}$`));
  await page.getByRole("region", { name: "Source file" }).getByText(name, { exact: true }).waitFor();
  await page.getByText("All options", { exact: true }).click();
  assert.equal(await page.getByLabel("Reference").count(), 0);
  assert.equal(await page.getByText("Full path to the exact reference FASTA or its library folder.").count(), 0);
  await page.getByRole("textbox", { name: "Read 2", exact: true }).fill(r2);
  const action = page.getByRole("region", { name: "Conversion action" });
  await action.getByRole("button", { name: "Convert", exact: true }).click();
  await action.getByRole("link", { name: "View job" }).waitFor();
  assert.equal(submitted.outdir, undefined, "blank Save under must defer to the configured output directory");
  assert.deepEqual(submitted, { to: "ubam", r1, r2, network: "off" });

  await page.reload();
  const saved = page.getByRole("link", { name: "View saved result" });
  await saved.waitFor();
  assert.equal(await saved.getAttribute("href"), `/next/jobs/${job.id.slice(0, 8)}`);
  await page.getByText(outName, { exact: true }).waitFor();
});

test(
  "the read-only preview reports unavailable conversion and never uses an unassigned file for a person",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await openPage(t);
    await page.goto(`${url}/next/task/convert/not-in-library`);
    await page.getByText("This person isn’t available in the library.").waitFor();
    assert.equal(await page.getByLabel("From").count(), 0);
    await page.getByRole("link", { name: "Use a different file" }).click();
    await page.getByRole("textbox", { name: "From", exact: true }).fill("/data/fixture.bam");
    await page.getByText(/This conversion isn’t available/).waitFor();
    assert.equal(await page.getByRole("button", { name: "Convert", exact: true }).isDisabled(), true);
    for (const route of ["bam/verify-conversion", "bam/remove-source"]) {
      const response = await fetch(`${url}/v1/ops/${route}`, {
        method: "POST",
        headers: { "content-type": "application/json", origin: url },
        body: "{}",
      });
      assert.equal(response.status, 404);
    }
    await page.setViewportSize({ width: 390, height: 900 });
    await assertMainFits(page);
  }
);

test("Library refreshes when a conversion finishes after leaving the form", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, guidedPreviewArgs);
  const page = await openPage(t);
  await page.clock.install();
  const library = await (await fetch(`${url}/v1/library`)).json();
  let finished = false;
  let jobReads = 0;
  await page.route(`${url}/v1/library`, (route) =>
    route.fulfill({
      json: {
        ...library,
        unassigned: finished
          ? [
              ...library.unassigned,
              {
                id: "conversion-output",
                name: "new-output.bam",
                tag: "BAM",
                status: "ready",
                size_gb: 1,
              },
            ]
          : library.unassigned,
      },
    })
  );
  await page.route(`${url}/v1/jobs/*`, (route) => {
    jobReads += 1;
    return route.fulfill({
      json: {
        id: route.request().url().split("/").at(-1),
        status: finished ? "succeeded" : "running",
      },
    });
  });
  await page.goto(`${url}/next/task/convert`);
  await page.getByRole("textbox", { name: "From", exact: true }).fill("/data/fixture.cram");
  await page.clock.fastForward(250);
  await page.getByRole("button", { name: "Convert", exact: true }).click();
  await page.getByRole("link", { name: "View job" }).waitFor();
  await page.getByRole("link", { name: "Library", exact: true }).click();
  assert.equal(await page.getByText("new-output.bam").count(), 0); // locator-guard: dynamic — fixture filename
  finished = true;
  await advancePoll(page, () => jobReads, 2_000, /\/v1\/jobs\/[^/]+$/);
  await page.getByText("new-output.bam").waitFor(); // locator-guard: dynamic — fixture filename
});

test("guided mock submissions cannot be enabled on the real API preview", { timeout: 10_000 }, async (t) => {
  await assert.rejects(startPreview(t, ["--mock-guided", "--api", "real"]), /requires a loopback mock preview/);
});

test(
  "the protected real review preview never proxies conversion follow-ups",
  {
    timeout: 15_000,
    skip:
      !existsSync(new URL("../scripts/real-api.mjs", import.meta.url)) &&
      "The protected real preview is not present on this branch",
  },
  async (t) => {
    const password = randomBytes(32).toString("hex");
    const token = randomBytes(16).toString("hex");
    const headers = { authorization: `Basic ${Buffer.from(`review:${password}`).toString("base64")}` };
    const upstream = createServer((request, response) => {
      if (request.headers.authorization !== `Bearer ${token}`) return response.writeHead(401).end();
      response
        .writeHead(200, { "content-type": "application/json" })
        .end(JSON.stringify({ name: "wgsextract", version: "fixture" }));
    });
    upstream.listen(0, "127.0.0.1");
    t.after(() => {
      upstream.closeAllConnections();
      upstream.close();
    });
    await once(upstream, "listening");
    const directory = new URL("../../../out/w5d/", import.meta.url);
    const discovery = new URL(`review-discovery-${process.pid}.json`, directory);
    const credentials = new URL(`review-password-${process.pid}`, directory);
    await mkdir(directory, { recursive: true });
    await writeFile(
      discovery,
      JSON.stringify({
        url: `http://127.0.0.1:${upstream.address().port}/v1`,
        token,
        pid: process.pid,
      }),
      { mode: 0o600, flag: "wx" }
    );
    t.after(() => unlink(discovery));
    await writeFile(credentials, password, { mode: 0o600, flag: "wx" });
    t.after(() => unlink(credentials));
    const url = await startPreview(
      t,
      [
        "--api",
        "real",
        "--server-json",
        fileURLToPath(discovery),
        "--review-password-file",
        fileURLToPath(credentials),
      ],
      headers
    );
    for (const route of ["bam/verify-conversion", "bam/remove-source"]) {
      const operation = `${url}/v1/ops/${route}`;
      assert.equal((await fetch(operation, { headers })).status, 404);
      const response = await fetch(operation, {
        method: "POST",
        headers: { ...headers, "content-type": "application/json", origin: url },
        body: "{}",
      });
      assert.equal(response.status, 404);
    }
  }
);

async function conversionFollowUps(t, options = {}) {
  const url = options.url ?? (await startPreview(t, guidedPreviewArgs));
  const page = await openPage(t);
  await page.clock.install();
  const source = "/data/fixture.bam";
  let converted = false;
  let verifyFinished = false;
  let jobReads = 0;
  let conversionId;
  let verificationId;
  let removeId;
  let moveAttempts = 0;
  let refusal;
  let hiddenJob = false;
  const recovery = "/data/.wgse-removed-1234567890abcdef/fixture.bam";
  const file = (path) => ({ path, sha256: "1".repeat(64) });
  const verify = "bam/verify-conversion";
  const remove = "bam/remove-source";
  await page.route(`${url}/v1/ops/reads/convert`, (route) => {
    if (route.request().method() === "POST") conversionId = route.request().headers()["x-wgse-job-id"];
    return route.continue();
  });
  await page.route(`${url}/v1/ops/${verify}`, (route) => {
    const request = route.request();
    if (request.method() === "GET")
      return route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: verify,
          params: {},
        },
      });
    assert.deepEqual(request.postDataJSON(), { conversion_job_id: conversionId });
    verificationId = request.headers()["x-wgse-job-id"];
    return route.fulfill({ status: 202, json: { id: verificationId } });
  });
  await page.route(`${url}/v1/ops/${remove}`, (route) => {
    const request = route.request();
    if (request.method() === "GET") {
      return route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: remove,
          params: {},
          destructive_allowed: options.allowed !== false,
        },
      });
    }
    moveAttempts += 1;
    assert.deepEqual(request.postDataJSON(), { verification_job_id: verificationId, confirmed: true });
    if (refusal) {
      return route.fulfill({
        status: refusal === "destructive" ? 403 : refusal === "busy" ? 503 : 409,
        json: { error: { code: refusal } },
      });
    }
    removeId = request.headers()["x-wgse-job-id"];
    if (options.lostMove) {
      hiddenJob = true;
      return route.abort();
    }
    return route.fulfill({ status: 202, json: { id: removeId } });
  });
  await page.route(`${url}/v1/jobs/*`, (route) => {
    jobReads += 1;
    const id = route.request().url().split("/").at(-1);
    if (id === verificationId) {
      if (!verifyFinished)
        return route.fulfill({ json: { id, op: verify, status: "running", progress: { stage: "verify_records" } } });
      return route.fulfill({
        json: {
          id,
          op: verify,
          status: "succeeded",
          result: {
            details: {
              verification: {
                conversion_job_id: conversionId,
                status: "equivalent",
                removable: true,
                ineligible: null,
                source: [file(source)],
                outputs: [file("/data/converted.cram")],
                index: file("/data/converted.cram.crai"),
                reference: "/data/reference.fa",
                records: 2,
                flag_counts: { 0: 1, 4: 1 },
              },
            },
          },
        },
      });
    }
    if (id === removeId) {
      if (hiddenJob) return route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } });
      return route.fulfill({
        json: {
          id,
          op: remove,
          status: "succeeded",
          result: {
            details: {
              removal: {
                verification_job_id: verificationId,
                source: file(source),
                recovery_path: recovery,
              },
            },
          },
        },
      });
    }
    return route.fulfill({ json: { id, status: converted ? "succeeded" : "running" } });
  });
  await page.route(`${url}/v1/jobs/*/log?tail=50`, (route) =>
    route.fulfill({ contentType: "text/plain", body: `Moved original to ${recovery}` })
  );
  await page.goto(`${url}/next/task/convert`);
  await page.getByRole("textbox", { name: "From", exact: true }).fill(source);
  await page.clock.fastForward(250);
  await page.getByRole("button", { name: "Convert", exact: true }).click();
  await page.getByText(/^Running · /).waitFor();
  const verifyButton = page.getByRole("button", { name: "Verify conversion", exact: true });
  assert.equal(await verifyButton.count(), 0);
  converted = true;
  await advancePoll(page, () => jobReads, 2_000, /\/v1\/jobs\/[^/]+$/);
  await verifyButton.click();
  await page.getByText("Comparing every alignment record…").waitFor();
  assert.equal(
    await page.getByRole("progressbar", { name: "Conversion verification progress" }).getAttribute("value"),
    null
  );
  const moveButton = page.getByRole("button", { name: "Move original to the recoverable folder", exact: true });
  assert.equal(await moveButton.count(), 0);
  verifyFinished = true;
  await advancePoll(page, () => jobReads, 1_000, /\/v1\/jobs\/[^/]+$/);
  await page.getByText("The files passed verification.").waitFor();
  const dialog = page.getByRole("dialog");
  return {
    page,
    dialog,
    moveButton,
    verificationId: () => verificationId,
    recovery,
    setRefusal: (code) => {
      refusal = code;
    },
    moveAttempts: () => moveAttempts,
    revealJob: () => {
      hiddenJob = false;
    },
    confirm: async () => {
      await moveButton.click();
      await dialog.getByRole("button", { name: "Move original", exact: true }).click();
    },
  };
}

test(
  "guided Convert shows evidence, confirms explicitly, and handles overlapping jobs and stale receipts",
  { timeout: 45_000 },
  async (t) => {
    const flow = await conversionFollowUps(t);
    const { page, dialog, moveButton } = flow;
    for (const label of ["File identity", "Reference MD5", "Record counts", "Index"]) {
      await page.getByText(label, { exact: true }).waitFor();
    }
    await moveButton.click();
    await dialog.getByText("/data/fixture.bam", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    await dialog.getByText("/data/.wgse-removed-*/fixture.bam", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    await dialog.getByText(/Don’t overwrite an existing file/).waitFor();
    const cancel = dialog.getByRole("button", { name: "Cancel" });
    assert.equal(await cancel.evaluate((button) => button === document.activeElement), true);
    await mkdir(new URL("../../../out/w5d/", import.meta.url), { recursive: true });
    for (const theme of ["light", "dark"]) {
      await cancel.click();
      await page.emulateMedia({ colorScheme: theme });
      await moveButton.click();
      await page.screenshot({
        path: fileURLToPath(new URL(`../../../out/w5d/confirm-${theme}.png`, import.meta.url)),
        animations: "disabled",
      });
    }
    await cancel.click();
    assert.equal(flow.moveAttempts(), 0);
    await page.setViewportSize({ width: 390, height: 900 });
    await moveButton.click();
    await assertMainFits(page);
    await page.keyboard.press("Escape");
    assert.equal(flow.moveAttempts(), 0);

    flow.setRefusal("in_use");
    await flow.confirm();
    await page.getByText(/Another job is running/).waitFor();
    flow.setRefusal("verification_required");
    await flow.confirm();
    await page.getByText(/This verification is no longer current/).waitFor();
    assert.equal(await moveButton.count(), 0);
    const old = flow.verificationId();
    await page.getByRole("button", { name: "Verify again", exact: true }).click();
    flow.setRefusal(undefined);
    await flow.confirm();
    assert.notEqual(flow.verificationId(), old);
    await page.getByText(flow.recovery, { exact: true }).waitFor();
    await page.getByRole("link", { name: "View move job" }).click();
    await page.reload();
    await page.getByText(flow.recovery, { exact: true }).waitFor();
    await page.getByRole("button", { name: "Read move job log" }).click();
    await page.getByText(`Moved original to ${flow.recovery}`, { exact: true }).waitFor();
  }
);

test(
  "guided Convert hides moves when opt-in is off and handles a server refusal at confirmation",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, guidedPreviewArgs);
    await Promise.all([
      (async () => {
        const disabled = await conversionFollowUps(t, { url, allowed: false });
        try {
          await disabled.page.getByText(/Moving the original is not available in this session\./).waitFor();
          assert.equal(await disabled.moveButton.count(), 0);
        } finally {
          await disabled.page.close();
        }
      })(),
      (async () => {
        const race = await conversionFollowUps(t, { url });
        try {
          race.setRefusal("busy");
          await race.confirm();
          await race.page.getByText(/so nothing was started/).waitFor();
          assert.equal(await race.moveButton.count(), 1);
          race.setRefusal("destructive");
          await race.confirm();
          await race.page.getByText(/Moving the original is not available in this session\./).waitFor();
          assert.equal(await race.moveButton.count(), 0);
        } finally {
          await race.page.close();
        }
      })(),
    ]);
  }
);

test("a lost response to a guided move is reconciled, never submitted again", { timeout: 45_000 }, async (t) => {
  const flow = await conversionFollowUps(t, { lostMove: true });
  await flow.confirm();
  await flow.page.getByText(/Don’t submit another move/).waitFor();
  assert.equal(await flow.moveButton.count(), 0);
  flow.revealJob();
  await flow.page.getByRole("button", { name: "Check status" }).click();
  await flow.page.getByText(flow.recovery, { exact: true }).waitFor();
  assert.equal(flow.moveAttempts(), 1);
});

test(
  "#2285: preflight recovers automatically after a transient 503 and shows Check again only on failure",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, guidedPreviewArgs);
    const page = await openPage(t);
    await page.clock.install();
    let cramAttempts = 0;
    let rejectBam = true;
    await page.route(`${url}/v1/estimate`, async (route) => {
      const body = route.request().postDataJSON();
      if (body.op === "reads/convert" && body.params.to === "cram") {
        cramAttempts += 1;
        if (cramAttempts === 1) {
          return route.fulfill({ status: 503, json: { error: { message: "Temporary outage" } } });
        }
      }
      if (body.op === "reads/sort" && rejectBam) {
        return route.fulfill({ status: 403, json: { error: { message: "Output is outside allowed folders" } } });
      }
      await route.fulfill({
        json: {
          ready: true,
          diagnostics: [],
          output_bytes: 3500,
          temp_bytes: null,
          wall_time_class: null,
          disk: [{ paths: [], estimated_bytes: 2000, available_bytes: 9000 }],
        },
      });
    });

    await page.goto(`${url}/next/task/convert`);
    await page.getByRole("textbox", { name: "From", exact: true }).fill("/data/fixture.bam");
    await page.clock.fastForward(250);
    const action = page.getByRole("region", { name: "Conversion action" });
    const convert = page.getByRole("button", { name: "Convert", exact: true });
    const checkAgain = action.getByRole("button", { name: "Check again", exact: true });

    await action.getByText("Time and space estimate unavailable.").waitFor();
    await checkAgain.waitFor();
    assert.equal(await convert.isDisabled(), true);

    // Without touching any inputs, automatic backoff retries and enables Run once 200 returns.
    await advancePoll(page, () => cramAttempts, 2_000, /\/v1\/estimate$/);
    await convert.and(page.locator(":enabled")).waitFor();
    assert.equal(cramAttempts, 2);
    assert.equal(await checkAgain.count(), 0);
    assert.equal(await action.getByText("Time and space estimate unavailable.").count(), 0);

    // On a 4xx rejection (no auto-retry), Check again stays available and recovers when clicked.
    await page.getByRole("group", { name: "Convert to" }).getByRole("radio", { name: /^BAM/ }).check();
    await page.clock.fastForward(250);
    await action.getByText("Output is outside allowed folders").waitFor(); // locator-guard: dynamic — mocked API error
    await checkAgain.waitFor();
    assert.equal(await convert.isDisabled(), true);
    rejectBam = false;
    await checkAgain.click();
    await convert.and(page.locator(":enabled")).waitFor();
    assert.equal(await checkAgain.count(), 0);
  }
);

test(
  "#2285: preflight refreshes on window focus and debounces visibilitychange + focus",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, guidedPreviewArgs);
    const page = await openPage(t);
    await page.clock.install();
    let ready = false;
    let cramCalls = 0;
    await page.route(`${url}/v1/estimate`, async (route) => {
      const body = route.request().postDataJSON();
      if (body.op === "reads/convert" && body.params.to === "cram") cramCalls += 1;
      await route.fulfill({
        json: {
          ready,
          diagnostics: ready
            ? []
            : [
                {
                  code: "index_missing",
                  message: "No usable index.",
                  repair_op: "reads/index",
                  path: body.params.input,
                },
              ],
          output_bytes: 3500,
          temp_bytes: null,
          wall_time_class: null,
          disk: [{ paths: [], estimated_bytes: 2000, available_bytes: 9000 }],
        },
      });
    });

    await page.goto(`${url}/next/task/convert`);
    await page.getByRole("textbox", { name: "From", exact: true }).fill("/data/fixture.bam");
    await page.clock.fastForward(250);
    const action = page.getByRole("region", { name: "Conversion action" });
    const convert = page.getByRole("button", { name: "Convert", exact: true });

    const repairLink = page
      .getByRole("list", { name: "Check results" })
      .getByRole("link", { name: "Open index repair" });
    await repairLink.waitFor();
    assert.equal(await convert.isDisabled(), true);
    assert.equal(await action.getByRole("button", { name: "Check again", exact: true }).count(), 0);

    // Returning via window focus alone rechecks and enables Run without editing inputs.
    const callsBeforeFocus = cramCalls;
    ready = true;
    await page.evaluate(() => {
      globalThis.dispatchEvent(new globalThis.Event("focus"));
    });
    await page.clock.fastForward(150);
    await convert.and(page.locator(":enabled")).waitFor();
    assert.equal(cramCalls, callsBeforeFocus + 1);

    // Back-to-back visibilitychange + focus coalesce into a single refresh.
    const callsBeforeCoalesce = cramCalls;
    ready = false;
    await page.evaluate(() => {
      document.dispatchEvent(new globalThis.Event("visibilitychange"));
      globalThis.dispatchEvent(new globalThis.Event("focus"));
    });
    await page.clock.fastForward(150);
    await repairLink.waitFor();
    assert.equal(await convert.isDisabled(), true);
    await page.clock.runFor(500);
    assert.equal(cramCalls, callsBeforeCoalesce + 1);
  }
);

test(
  "#2614: preflight refuses disallowed or read-only lab folders and offers the Allow Folder consent flow",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, guidedPreviewArgs);
    const page = await openPage(t);
    let state = "not_allowed";
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          remote: false,
          path: "/config.toml",
          target: "/config.toml",
          allowedRoots: state === "allowed" ? ["/lab"] : [],
          network: { consent: "deferred" },
        },
      })
    );
    await page.route("**/v1/ops/reads/convert", (route) =>
      route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "reads/convert",
          params: { properties: { input: { type: "string", format: "path" } } },
        },
      })
    );
    await page.route("**/v1/estimate", (route) => {
      if (state === "not_allowed") {
        return route.fulfill({
          json: {
            ready: false,
            diagnostics: [
              {
                code: "path_not_allowed",
                field: "outdir",
                severity: "error",
                path: "/lab",
                message:
                  "The lab folder /lab isn't in your allowed folders. Allow this folder or choose an output folder in Settings or for this run.",
              },
            ],
          },
        });
      }
      if (state === "not_writable") {
        return route.fulfill({
          json: {
            ready: false,
            diagnostics: [
              {
                code: "output_not_writable",
                field: "outdir",
                severity: "error",
                path: "/lab",
                message: "The lab folder /lab isn't writable. Choose an output folder in Settings or for this run.",
              },
            ],
          },
        });
      }
      return route.fulfill({ json: { ready: true, diagnostics: [] } });
    });
    await page.route("**/api/path/pick", (route) => {
      const { defaultPath, newRoot } = route.request().postDataJSON();
      assert.equal(defaultPath, "/lab");
      assert.equal(newRoot, true);
      return route.fulfill({ json: { path: "/lab", canonicalPath: "/lab" } });
    });
    const grants = [];
    await page.route("**/api/next/settings/allowed-roots", (route) => {
      grants.push(route.request().postDataJSON());
      state = "allowed";
      return route.fulfill({ json: { allowedRoots: ["/lab"], allowedRootLabels: ["/lab"] } });
    });

    await page.goto(`${url}/next/task/convert`);
    await page.getByRole("textbox", { name: "From", exact: true }).fill("/lab/sample.bam");
    const convert = page.getByRole("button", { name: "Convert", exact: true });
    await page.getByText("The lab folder /lab isn’t in your allowed folders.").waitFor();
    assert.equal(await convert.isDisabled(), true);

    await page.getByRole("button", { name: "Allow this folder", exact: true }).click();
    const confirmation = page.getByRole("group", { name: "Allow access to this folder?" });
    await confirmation.getByText("/lab", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    assert.equal(grants.length, 0);
    await confirmation.getByRole("button", { name: "Allow folder", exact: true }).click();
    await confirmation.waitFor({ state: "hidden" });
    assert.equal(grants[0].confirmedCanonicalPath, "/lab");
    await convert.and(page.locator(":enabled")).waitFor();

    state = "not_writable";
    await page.getByRole("textbox", { name: "From", exact: true }).fill("/lab/readonly.bam");
    await page.getByText("The lab folder /lab isn’t writable.").waitFor();
    assert.equal(await convert.isDisabled(), true);
    assert.equal(await page.getByRole("button", { name: "Allow this folder", exact: true }).count(), 0);
    await page.getByRole("link", { name: "Open Settings", exact: true }).waitFor();
  }
);
