import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, settledBoundingBoxes, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const { toolTaskHref } = await import("../src/tasks/routes.ts");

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

async function awaitClockedRequest(
  page,
  url,
  {
    method = "GET",
    pathname,
    matchRequest = () => true,
    trigger = async () => undefined,
    waitForReady = async () => undefined,
    expectedMs,
    label,
    awaitResponse = true,
  }
) {
  const origin = new URL(url).origin;
  const maxBudgetMs = expectedMs + Math.min(1_000, expectedMs);
  const tickMs = Math.min(500, Math.max(100, Math.floor(expectedMs / 2)));
  const isMatch = (request) => {
    const target = new URL(request.url());
    return (
      target.origin === origin &&
      (typeof pathname === "function" ? pathname(target.pathname) : target.pathname === pathname) &&
      request.method() === method &&
      matchRequest(request)
    );
  };
  let startedRequest = null;
  const onRequest = (request) => {
    if (!startedRequest && isMatch(request)) startedRequest = request;
  };
  page.on("request", onRequest);
  let paused = false;
  try {
    let startTime;
    const pauseDeadline = Date.now() + 5_000;
    for (let leadMs = 10; ;) {
      const attemptStarted = Date.now();
      const now = await page.evaluate(() => Date.now());
      try {
        startTime = now + leadMs;
        await page.clock.pauseAt(startTime);
        paused = true;
        break;
      } catch (error) {
        if (!/Cannot fast-forward to the past/i.test(String(error)) || Date.now() >= pauseDeadline) throw error;
        leadMs = Math.max(leadMs * 2, (Date.now() - attemptStarted) * 2);
      }
    }
    await trigger();
    await waitForReady();
    await page.evaluate(
      () => new Promise((resolve) => globalThis.queueMicrotask(() => globalThis.queueMicrotask(resolve)))
    );
    const deadlineTime = startTime + maxBudgetMs;
    let currentTime = startTime;
    while (!startedRequest && currentTime < deadlineTime) {
      const step = Math.min(tickMs, deadlineTime - currentTime);
      await page.clock.fastForward(step);
      currentTime += step;
      await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
      if (startedRequest) break;
    }
    if (!startedRequest) {
      startedRequest = await page.waitForRequest(isMatch, { timeout: 150 }).catch(() => null);
    }
    assert.ok(startedRequest, `Expected ${label} to start within ${maxBudgetMs}ms of fake time`);
    await page.clock.resume();
    paused = false;
    if (!awaitResponse) return { request: startedRequest, response: null };
    const settled = await startedRequest.response();
    assert.ok(settled, `Expected response for ${label}`);
    await settled.finished();
    return { request: startedRequest, response: settled };
  } finally {
    if (paused) await page.clock.resume().catch(() => undefined);
    page.off("request", onRequest);
  }
}

async function triggerDebouncedEstimate(
  page,
  url,
  trigger = async () => undefined,
  { matchRequest = () => true, waitForReady = async () => undefined, expectedDelayMs = 400, awaitResponse = true } = {}
) {
  return awaitClockedRequest(page, url, {
    method: "POST",
    pathname: "/v1/estimate",
    matchRequest,
    trigger,
    waitForReady,
    expectedMs: expectedDelayMs,
    label: "/v1/estimate",
    awaitResponse,
  });
}

async function advanceJobPoll(page, url, pathname, expectedIntervalMs, { awaitResponse = true } = {}) {
  return awaitClockedRequest(page, url, {
    method: "GET",
    pathname,
    expectedMs: expectedIntervalMs,
    label: typeof pathname === "string" ? pathname : "job poll",
    awaitResponse,
  });
}

test("busy capabilities retry without replacing the tool form with an error", async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage();
  let calls = 0;
  await page.route("**/v1/system", (route) => {
    calls++;
    return calls === 1
      ? route.fulfill({ status: 429, json: { error: { code: "busy", message: "Server busy" } } })
      : route.fulfill({ json: { architecture: "arm64", logical_cpus: 8, memory_bytes: 16e9 } });
  });
  const retried = page.waitForResponse(
    (response) => response.url().endsWith("/v1/system") && response.status() === 200
  );
  await page.goto(`${url}${toolTaskHref("coverage")}`);
  await retried;
  await page.getByRole("region", { name: "Tool actions" }).getByRole("button", { name: "Check inputs" }).waitFor();
  assert.equal(calls, 2);
  assert.equal(await page.getByText("Server busy", { exact: true }).count(), 0); // locator-guard: dynamic — injected server error
});

test("the mobile tool action strip leaves output details in the page and fits one row of buttons", async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage({ viewport: { width: 390, height: 844 } });
  await page.goto(`${url}${toolTaskHref("coverage")}`);
  const actions = page.getByRole("region", { name: "Tool actions" });
  const status = actions.getByRole("status");
  const check = actions.getByRole("button", { name: "Check inputs" });
  const run = actions.getByRole("button", { name: "Calculate coverage" });
  await page.getByText("Coverage table", { exact: true }).waitFor();
  assert.equal(await actions.getByText("Coverage table", { exact: true }).count(), 0);

  const [stripBox, statusBox, checkBox, runBox] = await settledBoundingBoxes(page, [actions, status, check, run]);
  assert.ok(statusBox.y + statusBox.height <= checkBox.y, "Status sits above the buttons");
  assert.equal(checkBox.y, runBox.y, "Both buttons fit on one row");
  assert.ok(stripBox.height < 100, `The action strip should be compact, not ${stripBox.height}px tall`);
  await assertMainFits(page);
});

test("German tools translate recipe controls without overflowing at 1024px", async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage({ locale: "de-DE", viewport: { width: 1024, height: 800 } });
  const operation = {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "reads/merge",
    kind: "job",
    params: {
      properties: { input: { type: "string", format: "path" }, merge_lanes: { type: "boolean", default: false } },
    },
  };
  await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [operation] } }));
  await page.route("**/v1/ops/reads/merge", (route) => route.fulfill({ json: operation }));
  await page.goto(`${url}/next/task/combine-split?tool=merge-fastq`);
  await page
    .getByRole("navigation", { name: "Aktion auswählen" }) // locator-guard: dynamic — translation under test
    .getByRole("link", { name: "FASTQ-Dateien zusammenführen", exact: true }) // locator-guard: dynamic — translation under test
    .waitFor();
  await page.getByText("Sequenzier-Lanes zusammenführen", { exact: true }).waitFor(); // locator-guard: dynamic — translation under test
  assert.equal(await page.getByText("Join sequencing lanes", { exact: true }).count(), 0);
  await assertMainFits(page);
});

test("#2009: callers share one input, one batch confirmation, and distinct results", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
  page.setDefaultTimeout(12_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  const recipes = ["call/all", "call/small", "call/sv", "call/cnv"].map((op) => ({
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op,
    kind: "job",
    params: { properties: { input: { type: "string", format: "path" } } },
  }));
  const reads = "/fixture/synthetic.bam";
  const reference = "/fixture/reference.fa";
  const receipts = [];
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "fixture",
            name: "Fixture",
            files: [{ id: "alignment", tag: "BAM", name: "synthetic.bam", location: reads, status: "ready" }],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: recipes } }));
  await page.route("**/v1/ops/**", (route) =>
    route.fulfill({ json: recipes.find(({ op }) => route.request().url().endsWith(`/ops/${op}`)) })
  );
  await page.route("**/v1/estimate?caller_checks=1", (route) => {
    const { params } = route.request().postDataJSON();
    assert.equal(params.input, reads);
    assert.equal(params.ref, reference);
    const diagnostics =
      params.caller === "freebayes"
        ? [{ code: "tool_missing", severity: "error", tool: "freebayes", message: "FreeBayes is not installed." }]
        : params.caller === "deepvariant" && params.gpu
          ? [{ code: "caller_backend_incompatible", severity: "error", message: "This host has no compatible GPU." }]
          : params.caller === "clair3"
            ? [
                {
                  code: "caller_input_incompatible",
                  severity: "error",
                  message: "This alignment is not from Nanopore.",
                },
              ]
            : [];
    return route.fulfill({ json: { ready: !diagnostics.length, diagnostics } });
  });
  await page.route("**/api/next/jobs?detail=1", (route) => route.fulfill({ json: { jobs: receipts } }));
  let submissions = 0;
  await page.route("**/v1/jobs/analysis-batch", (route) => {
    submissions++;
    const { op, jobs } = route.request().postDataJSON();
    assert.equal(op, undefined);
    assert.deepEqual(
      jobs.map(({ op }) => op),
      ["call/small", "call/small", "call/sv"]
    );
    for (const { id, op, params } of jobs) {
      assert.equal(params.input, reads);
      assert.equal(params.ref, reference);
      assert.equal(params.network, "off");
      assert.equal(params.download, undefined);
      assert.ok(params.outdir.startsWith("/fixture/results/") && params.outdir.endsWith(id));
      if (op === "call/sv") assert.equal(params.caller, "sniffles");
      receipts.push({ id, op, created: "2026-01-01", status: "succeeded" });
    }
    assert.equal(new Set(jobs.map(({ params }) => params.outdir)).size, 3);
    return route.fulfill({ status: 202, json: { ids: receipts.map(({ id }) => id) } });
  });

  for (const slug of ["deepvariant", "gatk", "clair3"]) {
    await page.goto(`${url}${toolTaskHref(slug)}`);
    await page.getByRole("link", { name: "Run several callers" }).click();
    await page.waitForURL(
      (target) => target.searchParams.get("tool") === slug && target.searchParams.get("callers") === "several"
    );
    await page.getByRole("table", { name: "Run several callers" }).waitFor();
    await page.getByRole("link", { name: "Back", exact: true }).click();
    await page.getByRole("link", { name: "Run several callers" }).waitFor();
  }
  await page.goto(`${url}/next/task/variants/${slugFor("fixture")}/${slugFor("alignment")}`);
  await page.getByRole("link", { name: "Run several callers" }).click();
  const matrix = page.getByRole("region", { name: "Run several callers" });
  assert.equal(await matrix.getByRole("textbox", { name: "Alignment (BAM or CRAM)" }).inputValue(), reads);
  await matrix.getByRole("textbox", { name: "Reference FASTA or library (optional)" }).fill(reference);
  await matrix.getByRole("textbox", { name: "Output folder" }).fill("/fixture/results");
  await matrix.getByRole("button", { name: "Select all" }).click();
  await matrix.getByText("10 selected").waitFor();
  await matrix.getByRole("checkbox", { name: "Use GPU for DeepVariant" }).check();
  await matrix.getByRole("button", { name: "Check callers" }).click();
  const setup = matrix.getByRole("link", { name: /freebayes/i });
  await setup.waitFor();
  assert.match(await setup.getAttribute("href"), /^\/next\/programs\?tool=freebayes&from=task%2Fvariants/);
  await matrix.getByText("This host has no compatible GPU.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
  await matrix.getByText("This alignment is not from Nanopore.").waitFor(); // locator-guard: dynamic — mocked caller diagnostic
  const review = matrix.getByRole("button", { name: "Review batch" });
  assert.ok(await review.isDisabled());
  await matrix.getByRole("button", { name: "Select none" }).click();
  await matrix.getByText("0 selected").waitFor();
  for (const name of ["bcftools · SNPs", "GATK HaplotypeCaller · SNPs + indels", "Sniffles · SVs"])
    await matrix.getByRole("checkbox", { name, exact: true }).check();
  await review.click();
  const confirm = page.getByRole("dialog", { name: "Review variant calls" });
  await confirm.getByText("synthetic.bam").waitFor(); // locator-guard: dynamic — fixture filename
  assert.equal(submissions, 0);
  await confirm.getByRole("button", { name: "Start 3 jobs" }).click(); // locator-guard: dynamic — fixture batch count
  await page.getByText("Batch results · 3 of 3 finished").click(); // locator-guard: dynamic — fixture batch count
  for (const [index, label] of [
    "bcftools · SNPs",
    "GATK HaplotypeCaller · SNPs + indels",
    "Sniffles · SVs",
  ].entries()) {
    const outcome = page.getByRole("listitem").filter({ hasText: label });
    assert.equal(
      await outcome.getByRole("link", { name: "View result" }).getAttribute("href"),
      `/next/jobs/${receipts[index].id.slice(0, 8)}`
    );
  }
  assert.equal(submissions, 1);
  await page.setViewportSize({ width: 680, height: 900 });
  await assertMainFits(page);
});

test("#2009: Classic file and quality operations open usable Next recipes", { timeout: 55_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const path = { type: "string", format: "path" };
  const paths = { type: "array", items: path };
  const toggle = { type: "boolean", default: false };
  const cases = [
    ["merge-fastq", "reads/merge", "Merge FASTQ files", "Join sequencing lanes", { input: path, merge_lanes: toggle }],
    ["split-fastq", "reads/split", "Split FASTQ file", "Separate paired reads", { input: path, split_pairs: toggle }],
    [
      "compare-raw",
      "microarray/compare",
      "Compare microarray files",
      "Second microarray file",
      { input: path, input2: path },
    ],
    [
      "liftover-raw",
      "microarray/liftover",
      "Change microarray reference build",
      "Target build",
      { input: path, target: { type: "string" } },
    ],
    ["merge-raw", "microarray/merge", "Merge microarray files", "Microarray files to merge", { inputs: paths }],
    ["unindex-vcf", "vcf/unindex", "Remove variant index", "This deletes the index file.", { vcf_input: path }],
    ["gvcf-to-vcf", "vcf/convert", "Convert gVCF to VCF", "Variant VCF to save", { vcf_input: path, output: path }],
    [
      "reference-n-counts",
      "ref/check",
      "Reference N counts",
      "Reference FASTA",
      { ref: path, count_ns: { type: "boolean", default: false } },
    ],
  ];
  const describe = Object.fromEntries(
    cases.map(([, op, , , fields]) => [
      op,
      {
        summary: "Fixture operation",
        certification: "Tested",
        command: "fixture",
        op,
        kind: "job",
        destructive: op === "vcf/unindex",
        params: { properties: { ...fields, outdir: path } },
      },
    ])
  );
  const chunks = [cases.slice(0, 4), cases.slice(4)];
  await runConcurrent(
    chunks.map((chunk) =>
      withPage(browser, { viewport: { width: 1440, height: 900 } }, async (page) => {
        if (chunk.some(([slug]) => slug === "unindex-vcf")) await page.clock.install();
        await page.route("**/v1/library", (route) =>
          route.fulfill({
            json: {
              people: [],
              unassigned: ["first.txt", "second.txt"].map((name) => ({
                id: name,
                kind: "RAW",
                name,
                location: `/allowed/${name}`,
                status: "ready",
                size_bytes: 30,
              })),
            },
          })
        );
        await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: Object.values(describe) } }));
        await page.route("**/v1/ops/**", (route) => {
          const op = route.request().url().split("/v1/ops/")[1];
          return route.fulfill({ json: describe[op] });
        });
        await page.route("**/v1/estimate", (route) =>
          route.fulfill({
            status: 403,
            json: { error: { code: "destructive", message: "Destructive actions are disabled." } },
          })
        );
        const actions = page.getByRole("region", { name: "Tool actions" });
        for (const [slug, , name, option] of chunk) {
          await page.goto(`${url}${toolTaskHref(slug)}`);
          const parts = page.getByRole("navigation", { name: "Choose what to do" });
          if (await parts.count()) {
            assert.equal(await parts.getByRole("link", { name, exact: true }).getAttribute("aria-current"), "page");
          }
          await page.getByText(option).first().waitFor();
          await actions.getByRole("button", { name: "Check inputs" }).waitFor();
          if (slug === "liftover-raw") {
            await page.getByLabel("Target build").selectOption("38");
            assert.equal(await page.getByLabel("Target build").inputValue(), "38");
          }
          if (slug === "merge-raw") {
            await page.getByText("Unassigned Library files", { exact: true }).click();
            await page.getByRole("checkbox", { name: "first.txt", exact: true }).check(); // locator-guard: dynamic — fixture filename
            await page.getByRole("checkbox", { name: "second.txt", exact: true }).check(); // locator-guard: dynamic — fixture filename
            const priority = page.getByRole("list", { name: "Files in priority order" });
            await priority.getByRole("button", { name: "Move second.txt earlier" }).click();
            assert.match(await priority.getByRole("listitem").first().textContent(), /1\. second\.txt/);
          }
          if (slug === "unindex-vcf") {
            const input = page.locator("#tool-field-vcf_input");
            if (!(await input.isVisible())) await page.getByRole("button", { name: "Change", exact: true }).click();
            await triggerDebouncedEstimate(page, url, () => input.fill("/allowed/calls.vcf.gz"));
            await actions.getByRole("status").getByText("Destructive actions are disabled.", { exact: true }).waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
            assert.ok(await actions.getByRole("button", { name }).isDisabled());
          }
        }
      })
    )
  );
});

test(
  "#1993: relatedness links restore three Library people and preflight accepts a browsed sketch separately",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 900, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-host";
    });
    await page.clock.install();
    const file = (id, name, kind) => ({
      id,
      name,
      kind,
      location: `/allowed/${name}`,
      status: "ready",
      size_bytes: 20,
    });
    const people = [
      {
        id: "child",
        name: "Child",
        relationship: "son",
        files: [
          { ...file("cram", "child.cram", "CRAM"), readiness: { index: "present" } },
          file("calls", "child.vcf.gz", "VCF"),
        ],
      },
      { id: "father", name: "Father", relationship: "father of Child", files: [file("bam", "father.bam", "BAM")] },
      { id: "mother", name: "Mother", relationship: "mother of Child", files: [file("vcf", "mother.vcf.gz", "VCF")] },
      { id: "kit", name: "Kit owner", files: [file("chip", "kit.txt", "KIT")] },
    ];
    await page.route(/\/v1\/library(\?|$)/, (route) => route.fulfill({ json: { people, unassigned: [] } }));
    await page.route("**/v1/ops", (route) =>
      route.fulfill({ json: { ops: [{ op: "ancestry/relate", kind: "job" }] } })
    );
    let relatednessRuns = 0;
    await page.route("**/v1/ops/ancestry/relate", (route) =>
      route.request().method() === "POST"
        ? route.fulfill({ status: 202, json: { id: `relatedness-${++relatednessRuns}` } })
        : route.fulfill({
            json: {
              summary: "Fixture operation",
              certification: "Tested",
              command: "fixture",
              op: "ancestry/relate",
              kind: "job",
              params: {
                required: ["inputs"],
                properties: {
                  inputs: { type: "array", items: { type: "string", format: "path" } },
                  ped: { type: ["string", "null"], format: "path", "x-ui-label": "Pedigree file" },
                  pedigree_records: { type: "array", items: { type: "string" } },
                  require_pair: { type: "boolean" },
                },
              },
            },
          })
    );
    await page.route(/\/api\/next\/jobs\/relatedness-\d+(?:\?connect=1)?$/, (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      return route.fulfill({
        json: {
          id,
          op: "ancestry/relate",
          status: "succeeded",
          result: {
            outputs: [
              { path: "/allowed/somalier/first.somalier", role: "somalier_sketch" },
              { path: "/allowed/relate.pairs.tsv", role: "relate_pairs" },
            ],
            metrics: id === "relatedness-1" ? { samples: 3, pairs: 3 } : {},
          },
        },
      });
    });
    await page.route(/\/v1\/browse\?/, (route) => {
      const query = new URL(route.request().url()).searchParams;
      return route.fulfill({
        json: query.has("root")
          ? {
              folder: "/allowed",
              entries: [
                {
                  kind: "VCF",
                  root: "root",
                  path: "blocks.g.vcf.gz",
                  name: "blocks.g.vcf.gz",
                  absolute: "/allowed/blocks.g.vcf.gz",
                },
              ],
            }
          : { entries: [{ kind: "directory", root: "root", path: "", name: "Allowed", absolute: "/allowed" }] },
      });
    });
    const estimates = [];
    await page.route("**/v1/estimate", (route) => {
      estimates.push(route.request().postDataJSON().params);
      return route.fulfill({ json: { ready: true, steps: ["Compare relatedness"], diagnostics: [], uncertainty: [] } });
    });

    await page.goto(`${url}/next/task/relatives/${slugFor("child")}/${slugFor("cram")}`);
    const checkbox = (name) => page.getByRole("checkbox", { name, exact: true });
    await page.getByText("1 file selected", { exact: true }).waitFor();
    assert.ok(await checkbox("Child").isChecked());
    assert.ok(await checkbox("Kit owner").isDisabled());
    await page.getByText(/Only microarray files/).waitFor();
    await page.getByRole("button", { name: "Check inputs" }).click();
    await page
      .getByRole("alert")
      .getByText(/Select at least two samples/)
      .waitFor();
    assert.equal(estimates.length, 0);
    await triggerDebouncedEstimate(page, url, () =>
      page.getByRole("combobox", { name: "Change file for Child" }).selectOption("calls")
    );
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    assert.deepEqual(estimates[0].inputs, ["/allowed/child.vcf.gz"]);
    assert.equal(estimates[0].require_pair, true);
    await checkbox("Father").press("Space");
    await checkbox("Mother").check();
    const link = page.url();
    assert.doesNotMatch(link, /allowed|vcf\.gz/);
    await triggerDebouncedEstimate(page, url, () => page.reload(), {
      waitForReady: () => page.getByText("3 files selected", { exact: true }).waitFor(),
    });
    assert.ok(
      (await checkbox("Child").isChecked()) &&
        (await checkbox("Father").isChecked()) &&
        (await checkbox("Mother").isChecked())
    );

    await triggerDebouncedEstimate(page, url, () => checkbox("Compare with family roles from your Library").check());
    await page.getByRole("row", { name: "Child Father Mother Unknown (0)" }).waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
    await page.getByText(/Parent links shown here are inferred/).waitFor();
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    assert.deepEqual(estimates.at(-1).inputs, [
      "/allowed/child.vcf.gz",
      "/allowed/father.bam",
      "/allowed/mother.vcf.gz",
    ]);
    assert.deepEqual(estimates.at(-1).pedigree_records, ["1,2,3,0", "2,0,0,0", "3,0,0,0"]);

    await page.getByRole("button", { name: "Add a file…" }).click();
    const picker = page.getByRole("dialog", { name: "Choose input file" });
    await picker.getByRole("button", { name: "Allowed", exact: true }).click(); // locator-guard: dynamic — fixture directory name
    await picker.getByRole("textbox", { name: "File name" }).waitFor();
    assert.equal(await picker.getByRole("button", { name: "blocks.g.vcf.gz" }).count(), 0); // locator-guard: dynamic — fixture filename
    await picker.getByRole("textbox", { name: "File name" }).fill("cousin.somalier");
    await triggerDebouncedEstimate(page, url, () => picker.getByRole("button", { name: "Use this file name" }).click());
    await page.getByText("4 files selected", { exact: true }).waitFor();
    assert.equal(page.url(), link);
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    assert.equal(estimates.at(-1).inputs.at(-1), "/allowed/cousin.somalier");
    await assertMainFits(page);

    await page.getByRole("button", { name: "Clear", exact: true }).click();
    await page.reload();
    await page.getByText("0 files selected", { exact: true }).waitFor();
    assert.equal(await checkbox("Child").isChecked(), false);
    await triggerDebouncedEstimate(page, url, () =>
      page.getByRole("button", { name: "Select all", exact: true }).click()
    );
    await page.getByText("3 files selected", { exact: true }).waitFor();
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    const strip = page.getByRole("region", { name: "Tool actions" });
    const status = strip.getByRole("status");
    await strip.getByRole("button", { name: "Compare samples", exact: true }).click();
    await status.getByText("3 samples, 3 pairs compared").waitFor();
    assert.doesNotMatch(await status.innerText(), /first\.somalier/);
    await strip.getByRole("button", { name: "Run again" }).click();
    await status.getByText("Done", { exact: true }).waitFor();
    await status.getByText("Relatedness estimates", { exact: true }).waitFor();
    assert.doesNotMatch(await status.innerText(), /first\.somalier/);
  }
);

const coverage = "qc/coverage";
const coverageUrl = `/next/task/check/${slugFor("example")}/${slugFor("reads")}?tool=coverage-sample`;
const ready = { ready: true, steps: [], diagnostics: [], uncertainty: [] };
async function coverageFixture(page, { status = "ready" } = {}) {
  await page.route("**/v1/library", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "example",
            name: "Example",
            files: [
              {
                id: "reads",
                name: "reads.bam",
                kind: "BAM",
                location: "/allowed/reads.bam",
                status,
                size_bytes: 4096,
                y_sex_evidence: { value: "Female", method: "declared", confidence: "high", declared: true },
              },
            ],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/v1/ops", (route) =>
    route.fulfill({
      json: {
        ops: [
          { op: coverage, kind: "query" },
          { op: "lineage/y-str", kind: "job" },
        ],
      },
    })
  );
  const describe = (op) =>
    op === coverage
      ? {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op,
          params: {
            required: [],
            properties: {
              input: { type: ["string", "null"], format: "path" },
              quick: { type: "boolean", default: false },
              bins: { type: "boolean", default: false },
              with_bins: { type: "boolean", default: false },
              wes: { type: "boolean", default: false },
              by: { type: ["string", "null"], format: "path" },
              min_depth: { type: "integer", default: 30 },
              region: { type: ["string", "null"] },
              table_format: { type: ["string", "null"], enum: ["tsv", "parquet", null] },
              status: { type: "boolean", default: false },
              ref: { type: ["string", "null"], format: "path" },
              outdir: { type: ["string", "null"], format: "path" },
              network: { type: ["string", "null"] },
              allow_large_download: { type: "boolean", default: false },
            },
          },
        }
      : {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op,
          params: {
            required: ["input"],
            properties: {
              input: { type: "string", format: "path" },
              network: { type: "string" },
              allow_large_download: { type: "boolean" },
              download: { type: "boolean" },
            },
          },
        };
  await page.route(`**/v1/ops/${coverage}`, (route) => route.fulfill({ json: describe(coverage) }));
  await page.route("**/v1/ops/lineage/y-str", (route) => route.fulfill({ json: describe("lineage/y-str") }));
}

test("#2907 A11: the Programs heading return action restores the unchanged task draft", async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "dependency-draft-fixture";
  });
  await coverageFixture(page);
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        ui: "next",
        appVersion: "1.0.0",
        workspace: "/fixture",
        path: "/fixture/config.toml",
        target: "/fixture/config.toml",
        network: { mode: "off", consent: "deferred", allowUpdateChecks: false },
        values: { output_directory: "", temp_directory: "", keep_awake: false },
      },
    })
  );
  await page.route("**/v1/estimate", (route) =>
    route.fulfill({
      json: {
        ...ready,
        ready: false,
        diagnostics: [{ code: "tool_missing", severity: "error", tool: "samtools", message: "Missing samtools." }],
      },
    })
  );
  await page.goto(`${url}/next/task/check?tool=coverage-sample`);
  const input = page.getByRole("textbox", { name: "Input file", exact: true });
  await input.fill("/allowed/manual-draft.bam");
  await page.getByRole("button", { name: "Check inputs", exact: true }).click();
  const dependency = page.locator('a[href^="/next/programs?tool=samtools&"]');
  await dependency.waitFor();
  const taskUrl = page.url();
  await dependency.click();
  const back = page
    .locator(".tool-inventory .heading .utility-actions")
    .getByRole("link", { name: "Back to your task", exact: true });
  await back.waitFor();
  assert.equal(await back.getAttribute("href"), new URL(taskUrl).pathname + new URL(taskUrl).search);
  assert.equal(await back.count(), 1);
  const check = page.getByRole("button", { name: "Check again", exact: true });
  const backBox = await back.boundingBox();
  const checkBox = await check.boundingBox();
  assert.equal(backBox.height, checkBox.height);
  await back.click();
  await page.waitForURL(taskUrl);
  assert.equal(await input.inputValue(), "/allowed/manual-draft.bam");
});

test(
  "#1993: a prefilled tool checks offline, debounces edits and ignores a stale preflight",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage();
    await coverageFixture(page);
    await page.clock.install();
    const estimateCalls = [];
    const submissions = [];
    page.on("request", (request) => {
      if (request.method() === "POST" && request.url().includes("/v1/ops/")) submissions.push(request.url());
    });
    const stale = Promise.withResolvers();
    const release = Promise.withResolvers();
    await page.route("**/v1/estimate", async (route) => {
      const { params } = route.request().postDataJSON();
      estimateCalls.push(params);
      if (params.input === "/allowed/stale.bam") {
        stale.resolve();
        await release.promise;
        return route
          .fulfill({
            json: {
              ...ready,
              ready: false,
              diagnostics: [{ code: "missing", severity: "error", message: "Old input was unavailable" }],
            },
          })
          .catch(() => undefined);
      }
      return route.fulfill({
        json: { ...ready, memory_bytes: params.input.endsWith("/reads.bam") ? 524288 : 1048576 },
      });
    });
    await page.goto(`${url}${coverageUrl}`);
    const strip = page.getByRole("region", { name: "Tool actions" });
    const input = page.getByRole("textbox", { name: "Input file" });
    try {
      await page.clock.runFor(450);
      await strip.getByText("512 KiB peak RAM").waitFor();
      await page.getByRole("button", { name: "Change", exact: true }).click();
      await input.fill("/allowed/stale.bam");
      await page.clock.runFor(450);
      await stale.promise;
      await strip.getByRole("status").filter({ hasText: "Checking…" }).waitFor();
      // #2907 C5: the live status owns progress; disabled controls keep action names.
      assert.equal(await strip.getByText("Checking…", { exact: true }).count(), 1);
      assert.equal(await strip.getByRole("button", { name: "Recheck", exact: true }).isDisabled(), true);
      assert.equal(await strip.getByRole("button", { name: "Checking…", exact: true }).count(), 0);

      await input.fill("");
      await page.clock.runFor(450);
      await strip.getByText("Incomplete", { exact: true }).waitFor();
      assert.equal(estimateCalls.length, 2);
      await input.fill("/allowed/draft.bam");
      await page.clock.runFor(100);
      await input.fill("/allowed/final.bam");
      await page.clock.runFor(450);
      await strip.getByText("1 MiB peak RAM").waitFor();
      assert.deepEqual(estimateCalls, [
        { input: "/allowed/reads.bam", quick: true, network: "off", allow_large_download: false },
        { input: "/allowed/stale.bam", quick: true, network: "off", allow_large_download: false },
        { input: "/allowed/final.bam", quick: true, network: "off", allow_large_download: false },
      ]);
    } finally {
      release.resolve();
    }
    await page.clock.runFor(800);
    await strip.getByText("Ready", { exact: true }).waitFor();
    assert.equal(await strip.getByText("Old input was unavailable").count(), 0); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(estimateCalls.length, 3);
    assert.deepEqual(submissions, []);
    await strip.getByRole("button", { name: "Recheck" }).waitFor();
    await page.goto(`${url}/next/task/haplogroups/${slugFor("example")}/${slugFor("reads")}?tool=y-str`);
    await strip.getByText(/Sample sex is recorded as female \(declared\)/).waitFor();
    await page.clock.runFor(450);
    assert.equal(estimateCalls.length, 3);
  }
);

test(
  "#2003: a blocked tool links to the index repair with the affected file filled in",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage();
    await coverageFixture(page);
    await page.clock.install();
    await page.route("**/v1/library", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    const input = "/allowed/reads.bam";
    await page.route("**/v1/ops", (route) =>
      route.fulfill({
        json: {
          ops: [
            { op: coverage, kind: "query" },
            { op: "reads/index", kind: "job" },
          ],
        },
      })
    );
    await page.route("**/v1/ops/reads/index", (route) =>
      route.fulfill({
        json: {
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "reads/index",
          kind: "job",
          params: {
            required: ["input"],
            properties: {
              input: { type: "string", format: "path" },
            },
          },
        },
      })
    );
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json:
          route.request().postDataJSON().op === "reads/index"
            ? ready
            : {
                ...ready,
                ready: false,
                diagnostics: [
                  {
                    code: "index_missing",
                    field: "input",
                    severity: "error",
                    message: "No usable index was found.",
                    repair: { op: "reads/index", path: input, params: { input } },
                  },
                ],
              },
      })
    );
    const submissions = [];
    page.on("request", (request) => {
      if (request.method() === "POST" && request.url().includes("/v1/ops/")) submissions.push(request.url());
    });
    await page.goto(`${url}/next/task/check?tool=coverage-sample`);
    const strip = page.getByRole("region", { name: "Tool actions" });
    const field = page.getByRole("textbox", { name: /input/i });
    await triggerDebouncedEstimate(page, url, () => field.fill(input));
    await strip.getByText("Blocked", { exact: true }).waitFor();
    const schemaLoaded = page.waitForResponse(
      (res) =>
        new URL(res.url()).origin === new URL(url).origin && new URL(res.url()).pathname === "/v1/ops/reads/index"
    );
    void schemaLoaded.catch(() => undefined);
    await triggerDebouncedEstimate(page, url, () => strip.getByRole("link", { name: "Open index repair" }).click(), {
      waitForReady: async () => {
        await page.waitForURL(/\/next\/task\/check\?tool=sort-index&op=reads%2Findex&repair=/);
        await schemaLoaded;
        await strip.getByRole("button", { name: "Check inputs" }).waitFor();
      },
    });
    await strip.getByText("Ready", { exact: true }).waitFor();
    assert.equal(await field.inputValue(), input);
    assert.doesNotMatch(page.url(), /reads\.bam/);
    assert.deepEqual(submissions, []);
  }
);

test(
  "#1993: the tool strip stays in the form and reports blocked, running, done, failed and stopped",
  { timeout: 55_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1440, height: 900 } });
    await coverageFixture(page);
    await page.clock.install();
    let blocked = true;
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: blocked
          ? {
              ...ready,
              ready: false,
              diagnostics: [
                {
                  code: "index_missing",
                  field: "input",
                  severity: "error",
                  message: "No usable index was found.",
                  repair_op: "reads/index",
                },
              ],
            }
          : {
              ...ready,
              memory_bytes: null,
              temp_bytes: null,
              output_bytes: null,
              download_bytes: null,
              threads: null,
              disk: null,
              wall_time_class: null,
              uncertainty: ["Unreported values are unknown. This check does not run the operation."],
            },
      })
    );
    const jobs = new Map();
    let count = 0;
    let stops = 0;
    let listUnavailable = false;
    let logRequests = 0;
    const releaseLog = Promise.withResolvers();
    const releaseSubmission = Promise.withResolvers();
    t.after(() => releaseSubmission.resolve());
    const recorded = "wgsextract --network off qc coverage --quick --input '/resolved/reads file.bam'";
    await page.route(`**/v1/ops/${coverage}`, async (route) => {
      if (route.request().method() !== "POST") return route.fallback();
      const id = `sample-${++count}`;
      const created = new Date(Date.now() - 10_000).toISOString();
      const invocation = { shell: "posix", command: recorded };
      const job = { id, op: coverage, status: "running", started: created, created, invocation };
      jobs.set(id, job);
      await releaseSubmission.promise;
      return route.fulfill({ status: 202, json: job });
    });
    // #2785: the strip follows the shared jobs store, so job state arrives through the
    // global event stream and the jobs list instead of per-job polls.
    await page.route("**/v1/jobs?detail=1", (route) =>
      listUnavailable ? route.fulfill({ status: 503, json: {} }) : route.fulfill({ json: { jobs: [...jobs.values()] } })
    );
    const frames = [];
    await page.route("**/v1/jobs/events", (route) =>
      route.fulfill({ contentType: "text/event-stream", body: frames.splice(0).join("") })
    );
    const sendFrame = async (type, data) => {
      frames.push(`event: ${type}\ndata: ${JSON.stringify(data)}\n\n`);
      await advanceJobPoll(page, url, "/v1/jobs/events", 5_000);
    };
    const advanceJobsList = () => advanceJobPoll(page, url, "/v1/jobs", 5_000);
    await page.route(/\/v1\/jobs\/sample-\d+(?:\/log\?.*)?$/, async (route) => {
      const path = new URL(route.request().url()).pathname;
      const id = path.split("/")[3];
      if (path.endsWith("/log")) {
        if (++logRequests === 1) {
          await releaseLog.promise;
          return route.fulfill({ body: "Stale log." }).catch(() => undefined);
        }
        return route.fulfill({ body: "Fixture command exited before writing results." });
      }
      const job = jobs.get(id);
      if (route.request().method() === "DELETE") {
        stops++;
        job.status = "cancelled";
        job.finished = new Date().toISOString();
      }
      return route.fulfill({ json: job });
    });

    const strip = page.getByRole("region", { name: "Tool actions" });
    const status = strip.getByRole("status");
    const button = (name) => strip.getByRole("button", { name, exact: true });
    await triggerDebouncedEstimate(page, url, () => page.goto(`${url}${coverageUrl}`), {
      waitForReady: () => button("Estimate coverage").waitFor(),
    });
    await strip.getByText("Blocked", { exact: true }).waitFor();
    await strip.getByText("The file is missing an index", { exact: true }).waitFor();
    assert.equal(await strip.getByText("No usable index was found.", { exact: false }).isVisible(), false); // locator-guard: dynamic — mocked diagnostic or log line
    await strip.getByRole("link", { name: "Open index repair" }).waitFor();
    blocked = false;
    await button("Recheck").click();
    const plan = page.getByRole("region", { name: "Before you run" });
    await plan.getByText("No time or space estimate for this tool.").waitFor();
    assert.doesNotMatch(await plan.innerText(), /Unknown|No steps were estimated|Filesystem budget/i);
    await button("Estimate coverage").click();
    // #2907 C5: Starting is announced once, with the disabled run action still identifiable.
    await status.getByText("Starting…", { exact: true }).waitFor();
    assert.equal(await strip.getByText("Starting…", { exact: true }).count(), 1);
    assert.equal(await button("Estimate coverage").isDisabled(), true);
    assert.equal(await button("Starting…").count(), 0);
    releaseSubmission.resolve();
    await status.getByText("Running", { exact: true }).waitFor();
    await strip.getByText(/elapsed/).waitFor();
    assert.doesNotMatch(await status.innerText(), /elapsed/);
    assert.equal(await strip.getByRole("progressbar").getAttribute("value"), null);
    for (const width of [1440, 1024, 768]) {
      await page.setViewportSize({ width, height: 900 });
      const [article, parts, bar] = await settledBoundingBoxes(page, [
        page.locator("main article.task-tool").first(),
        page.getByRole("navigation", { name: "Choose what to do" }),
        strip,
      ]);
      assert.ok(
        Math.abs(bar.x - article.x) < 1 && Math.abs(bar.width - article.width) < 1,
        `The tool strip should align to the form at ${width}px`
      );
      assert.ok(bar.y >= parts.y + parts.height, `The tool strip should stay below the task's tools at ${width}px`);
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    const nav = page.getByRole("navigation", { name: "WGS Extract" });
    const progress = { fraction: 0.5, fraction_scope: "job" };
    jobs.get("sample-1").progress = progress;
    await sendFrame("progress", { job_id: "sample-1", op: coverage, seq: 1, progress });
    await strip.getByText("50%", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    assert.equal(
      await nav.getByRole("progressbar").count(),
      0,
      "Sidebar hides the running tool job already shown in ToolRunStrip (#2286)"
    );
    assert.equal(await strip.getByLabel("Recorded command").textContent(), recorded);
    jobs.get("sample-1").status = "succeeded";
    jobs.get("sample-1").finished = new Date().toISOString();
    jobs.get("sample-1").result = { metrics: { ard_mapped: 29.4 } };
    await sendFrame("status", { job_id: "sample-1", op: coverage, status: "succeeded" });
    await status.getByText("Done", { exact: true }).waitFor();
    await status.getByText(/29.4× mean depth/).waitFor();
    await strip.getByRole("link", { name: "View result" }).waitFor();
    await button("Edit inputs").click();
    assert.equal(count, 1);
    await page.getByRole("button", { name: "Change", exact: true }).click();
    const input = page.getByRole("textbox", { name: "Input file" });
    assert.equal(await input.inputValue(), "/allowed/reads.bam");
    await triggerDebouncedEstimate(page, url, () => input.fill("/allowed/revised.bam"));
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    await button("Estimate coverage").click();
    await status.getByText("Running", { exact: true }).waitFor();
    await strip.getByRole("progressbar").waitFor();
    assert.equal(await nav.getByRole("progressbar").count(), 0);
    listUnavailable = true;
    await advanceJobsList();
    await status.getByText("Could not refresh job status").waitFor();
    assert.equal(await strip.getByRole("progressbar").count(), 0);
    listUnavailable = false;
    await advanceJobsList();
    await status.getByText("Running", { exact: true }).waitFor();
    await strip.getByRole("progressbar").waitFor();
    jobs.get("sample-2").status = "failed";
    jobs.get("sample-2").error = { message: "Could not read the alignment." };
    await advanceJobsList();
    await status.getByText("Failed", { exact: true }).waitFor();
    await status.getByText("Could not read the alignment.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    try {
      const logRequest = (request) => new URL(request.url()).pathname.endsWith("/sample-2/log");
      const firstLog = page.waitForRequest(logRequest);
      void firstLog.catch(() => undefined);
      const disclosure = strip.locator("details.job-log > summary");
      await disclosure.click();
      await firstLog;
      await strip.getByText("Loading log…").waitFor();
      const opened = strip.locator("details.job-log[open]");
      const aborted = page.waitForEvent("requestfailed", logRequest);
      void aborted.catch(() => undefined);
      await disclosure.click();
      await opened.waitFor({ state: "hidden" });
      await aborted;
      await disclosure.press("Enter");
      await opened.waitFor();
      await strip.getByText("Fixture command exited before writing results.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    } finally {
      releaseLog.resolve();
    }

    await triggerDebouncedEstimate(page, url, () => button("Edit inputs").click());
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    await button("Estimate coverage").click();
    await button("Stop…").click();
    const dialog = page.getByRole("dialog", { name: "Stop this job?" });
    await dialog.getByRole("button", { name: "Keep running" }).click();
    assert.equal(stops, 0);
    await button("Stop…").click();
    await dialog.getByRole("button", { name: "Stop job" }).click();
    await status.getByText("Stopped", { exact: true }).waitFor();
    // #2907 C7: the atomic live region retains Stopped without a second stopped sentence.
    assert.equal(await status.innerText(), "Stopped");
    assert.equal(await strip.getByText("The job was stopped.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C7 regression for removed duplicate text
    assert.equal(await status.getAttribute("aria-atomic"), "true");
    assert.equal(stops, 1);

    await triggerDebouncedEstimate(page, url, () => button("Edit inputs").click());
    // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
    await page
      .getByRole("region", { name: "Tool actions" })
      .getByRole("status")
      .filter({ hasText: /^Ready$/ })
      .waitFor();
    assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
    await button("Estimate coverage").click();
    await status.getByText("Running", { exact: true }).waitFor();
    jobs.get("sample-4").status = "interrupted";
    await sendFrame("status", { job_id: "sample-4", op: coverage, status: "interrupted" });
    await status.getByText("Interrupted", { exact: true }).waitFor();
  }
);

const microarrayOpFixture = {
  summary: "Fixture operation",
  certification: "Tested",
  command: "fixture",
  op: "microarray/make",
  kind: "job",
  params: {
    required: ["input"],
    properties: {
      input: { type: "string", format: "path" },
      formats: { type: "string" },
      download: { type: "boolean", default: false },
      aadr_sample_id: { type: "string" },
    },
  },
};

function microarrayReferencesFixture(aadrState) {
  return {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: {},
      managedResources: {
        hg38: { "microarray-targets": "installed" },
        hg19: { "microarray-targets": "installed" },
        shared: { aadr: aadrState },
      },
      vepCache: { versions: [] },
    },
    listing: { genomes: [] },
    removalAllowed: false,
    downloadsAvailable: true,
  };
}

test(
  "#2526: ToolForm refreshes CombinedKit retention for a manual source and explicit ref",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.clock.install();
    const operation = {
      ...microarrayOpFixture,
      params: {
        ...microarrayOpFixture.params,
        properties: { ...microarrayOpFixture.params.properties, ref: { type: "string", format: "path" } },
      },
    };
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [operation] } }));
    await page.route("**/v1/ops/microarray/make", (route) => route.fulfill({ json: operation }));
    await page.route("**/api/next/references", (route) =>
      route.fulfill({ json: microarrayReferencesFixture("installed") })
    );
    const explicitRef = Promise.withResolvers();
    await page.route("**/v1/estimate", async (route) => {
      const { params } = route.request().postDataJSON();
      if (params.ref) await explicitRef.promise;
      return route.fulfill({
        json: { ready: true, steps: [], diagnostics: [], uncertainty: [], retains_combined_kit: !params.ref },
      });
    });

    await page.goto(`${url}/next/task/microarray?tool=microarray`);
    const formats = page.getByRole("group", { name: "Which files" });
    await formats.getByRole("checkbox", { name: "AADR · 1240K", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await triggerDebouncedEstimate(page, url, () => page.locator("#tool-field-input").fill("/allowed/manual.bam"));
    const start = page.getByRole("button", { name: "Make microarray files", exact: true });
    await start.and(page.locator(":enabled")).waitFor();
    const qualified = formats.getByText("CombinedKit v5 isn’t saved with an AADR panel, except for CHM13/T2T inputs.", {
      exact: true,
    });
    const omitted = formats.getByText("CombinedKit v5 won’t be saved in this AADR export.", { exact: true });
    assert.equal(await qualified.count(), 0);

    await page.getByText("More options", { exact: true }).click();
    await triggerDebouncedEstimate(page, url, () => page.locator("#tool-field-ref").fill("/allowed/alternate.fa"), {
      awaitResponse: false,
    });
    try {
      await qualified.waitFor();
      assert.equal(await omitted.count(), 0);
    } finally {
      explicitRef.resolve();
    }
    await omitted.waitFor();
    assert.equal(await qualified.count(), 0);
  }
);

test(
  "#2201: removing AADR 2M after preflight clears stale ToolForm parameters and disables Start until reinstalled",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.clock.install();
    let aadrState = "installed";
    let holdReferences = null;
    const jobList = [];
    const estimates = [];
    const submissions = [];
    await page.route("**/api/next/references", async (route) => {
      if (holdReferences) {
        const gate = holdReferences;
        holdReferences = null;
        await gate.promise;
      }
      return route.fulfill({ json: microarrayReferencesFixture(aadrState) }).catch(() => undefined);
    });
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => route.fulfill({ json: { jobs: jobList } }));
    await page.route(/\/(?:v1|api\/next)\/jobs\/microarray-run-1(?:\?.*)?$/, (route) =>
      route.fulfill({
        json: {
          id: "microarray-run-1",
          op: "microarray/make",
          status: "succeeded",
          created: "2026-01-01T00:03:00Z",
          finished: "2026-01-01T00:03:05Z",
        },
      })
    );
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [microarrayOpFixture] } }));
    await page.route("**/v1/ops/microarray/make", (route) => {
      if (route.request().method() === "POST") {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 202, json: { id: "microarray-run-1" } });
      }
      return route.fulfill({ json: microarrayOpFixture });
    });
    await page.route("**/v1/estimate", (route) => {
      const body = route.request().postDataJSON();
      estimates.push({ aadrState, formats: body?.params?.formats });
      return route.fulfill({ json: { ready: true, steps: [], diagnostics: [], uncertainty: [] } });
    });

    await page.goto(`${url}/next/task/microarray?tool=microarray`);
    const formats = page.getByRole("group", { name: "Which files" });
    const aadr2m = formats.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.and(page.locator(":enabled")).waitFor();
    await formats.getByRole("button", { name: "Select none" }).click();
    await formats.getByRole("checkbox", { name: "23andMe · v5", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.check();
    await triggerDebouncedEstimate(page, url, () => page.locator("#tool-field-input").fill("/allowed/sample.bam"));

    const start = page.getByRole("button", { name: "Make microarray files", exact: true });
    await start.and(page.locator(":enabled")).waitFor();
    assert.equal(estimates.at(-1)?.formats, "23andme_v5,aadr_2m");

    // Removing AADR 2M clears stale checked params, disables Start, and displays the resource error.
    aadrState = "missing";
    jobList.push({
      id: "aadr-uninstall-1",
      op: "ref/remove",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:01:00Z",
      finished: "2026-01-01T00:01:05Z",
    });
    await advanceJobPoll(page, url, "/api/next/jobs", 5_000);
    const formatsError = page.locator("#tool-field-formats-error");
    await formatsError.waitFor({ timeout: 12_000 });
    assert.match(await formatsError.innerText(), /Needs the AADR SNP panels/);
    assert.equal(await aadr2m.isDisabled(), true);
    assert.equal(await aadr2m.isChecked(), false);
    assert.equal(await start.isDisabled(), true);
    assert.equal(estimates.filter((entry) => entry.aadrState === "missing").length, 0);

    // Reinstalling AADR 2M clears the error, runs a fresh preflight, and re-enables Start.
    const countBeforeReinstall = estimates.length;
    const reinstallRefresh = Promise.withResolvers();
    holdReferences = reinstallRefresh;
    aadrState = "installed";
    jobList.push({
      id: "aadr-reinstall-2",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:02:00Z",
      finished: "2026-01-01T00:02:05Z",
    });
    try {
      await advanceJobPoll(page, url, "/api/next/jobs", 5_000);
      await triggerDebouncedEstimate(
        page,
        url,
        () => {
          reinstallRefresh.resolve();
        },
        {
          waitForReady: async () => {
            await aadr2m.and(page.locator(":enabled")).waitFor({ timeout: 12_000 });
            await formatsError.waitFor({ state: "hidden", timeout: 12_000 });
          },
        }
      );
    } finally {
      holdReferences = null;
      reinstallRefresh.resolve();
    }
    await start.and(page.locator(":enabled")).waitFor({ timeout: 12_000 });
    assert.equal(await aadr2m.isChecked(), true);
    assert.ok(estimates.length > countBeforeReinstall);
    assert.equal(estimates.at(-1)?.formats, "23andme_v5,aadr_2m");

    // Submitting a job and then uninstalling AADR 2M must prevent Run again from reusing stale params.
    await start.click();
    const strip = page.getByRole("region", { name: "Tool actions" });
    await strip.getByRole("button", { name: "Run again", exact: true }).waitFor();
    assert.equal(submissions.length, 1);
    aadrState = "missing";
    jobList.push({
      id: "aadr-uninstall-3",
      op: "ref/remove",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:04:00Z",
      finished: "2026-01-01T00:04:05Z",
    });
    await advanceJobPoll(page, url, "/api/next/jobs", 5_000);
    await formats.getByText(/AADR formats \(HO, 1240K, 2M\) are unavailable until/).waitFor({ timeout: 12_000 });
    await strip.getByRole("button", { name: "Run again", exact: true }).click();
    await formatsError.waitFor({ timeout: 12_000 });
    assert.match(await formatsError.innerText(), /Needs the AADR SNP panels/);
    assert.equal(await start.isDisabled(), true);
    assert.equal(submissions.length, 1);
  }
);

test(
  "#2192: a task's tools render finalized WGS Extract icons, and tools without one render none",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    // Generating cFASTA now opens the guided page; converting cFASTA to gVCF still uses the full tool form.
    const cfastaToolHref = toolTaskHref("consensus-fasta", { op: "consensus/to-gvcf" });
    const iconGroups = [
      [
        [
          "/next/task/extract",
          [
            ["Region or gene", "chromosome"],
            ["Y chromosome", "y-chromosome"],
            ["Mitochondrial DNA", "mtdna"],
          ],
        ],
        [
          "/next/task/haplogroups?tool=y-haplogroup",
          [
            ["Y haplogroup", "haplogroup"],
            ["Ancestral Roots (an Admixture calculator)", "ancestry"],
          ],
        ],
        ["/next/task/align", [["Realign", "reference-genome"]]],
        ["/next/task/variants", [["Variant calling", "vcf"]]],
        ["/next/task/check", [["Detailed Coverage", "coverage"]]],
      ],
    ];
    await runConcurrent([
      ...iconGroups.map((group) =>
        withPage(browser, { viewport: { width: 1280, height: 900 } }, async (page) => {
          await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [] } }));
          const parts = page.getByRole("navigation", { name: "Choose what to do", exact: true });
          for (const [href, expectedTools] of group) {
            await page.goto(`${url}${href}`);
            await parts.waitFor();
            for (const [label, icon] of expectedTools) {
              assert.equal(
                await parts
                  .getByRole("link", { name: label, exact: true })
                  .locator(`svg[data-wgse-icon="${icon}"][aria-hidden="true"]`)
                  .count(),
                1,
                `Tool ${label} should render ${icon}`
              );
            }
          }
        })
      ),
      withPage(browser, { viewport: { width: 1280, height: 900 } }, async (page) => {
        await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [] } }));
        const parts = page.getByRole("navigation", { name: "Choose what to do", exact: true });
        await page.goto(`${url}/next/task/combine-split`);
        const fastqLink = parts.getByRole("link", { name: "Merge FASTQ files", exact: true });
        await fastqLink.waitFor();
        assert.equal(await fastqLink.locator("svg").count(), 0);

        await page.goto(`${url}${cfastaToolHref}`);
        await parts.waitFor();
        assert.equal(
          await parts
            .getByRole("link", { name: "Generate cFASTA (consensus FASTA, .cfa)", exact: true })
            .locator('svg[data-wgse-icon="cfasta"][aria-hidden="true"]')
            .count(),
          1,
          "Tool Generate cFASTA (consensus FASTA, .cfa) should render cfasta"
        );
        const activeIcon = parts.locator('[aria-current="page"] svg[data-wgse-icon="cfasta"][aria-hidden="true"]');
        await activeIcon.waitFor();
        const iconState = await activeIcon.evaluate((svg) => {
          const children = [...svg.querySelectorAll("path, rect, circle, ellipse")];
          const box = svg.getBoundingClientRect();
          return {
            ns: svg.namespaceURI,
            stroke: svg.getAttribute("stroke"),
            width: svg.getAttribute("width"),
            childCount: children.length,
            allSvgNs: children.every((node) => node.namespaceURI === "http://www.w3.org/2000/svg"),
            boxWidth: box.width,
            boxHeight: box.height,
          };
        });
        assert.equal(iconState.ns, "http://www.w3.org/2000/svg");
        assert.equal(iconState.stroke, "currentColor");
        assert.equal(iconState.width, "16");
        assert.ok(iconState.childCount > 0);
        assert.equal(iconState.allSvgNs, true);
        assert.ok(iconState.boxWidth >= 16 && iconState.boxHeight >= 16);

        await assertMainFits(page);
      }),
    ]);
  }
);

test("#2195: destructive ToolForm operations require explicit confirmation before submitting", async (t) => {
  const url = await startPreview(t);
  const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
  page.setDefaultTimeout(12_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.clock.install();
  const samplePath = "/fixture/sample.bam";
  const bamUnindex = {
    certification: "Tested",
    command: "fixture",
    op: "reads/unindex",
    kind: "job",
    destructive: true,
    summary: "Delete the input's index files (`.bai`, `.crai`, `.csi`).",
    params: {
      properties: {
        input: { type: "string", format: "path", "x-ui-path-kind": "file" },
      },
      required: ["input"],
    },
  };
  const submissions = [];
  const jobs = new Map();
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "fixture",
            name: "Fixture",
            files: [{ id: "alignment", tag: "BAM", name: "sample.bam", location: samplePath, status: "ready" }],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [bamUnindex] } }));
  await page.route("**/v1/ops/reads/unindex", (route) => {
    if (route.request().method() === "GET") {
      return route.fulfill({ json: bamUnindex });
    }
    const id = route.request().headers()["x-wgse-job-id"] ?? `unindex-${submissions.length + 1}`;
    const body = route.request().postDataJSON();
    const now = new Date().toISOString();
    submissions.push({ id, body });
    jobs.set(id, {
      id,
      op: "reads/unindex",
      status: "succeeded",
      created: now,
      started: now,
      finished: now,
      result: { metrics: { removed_indexes: 1 } },
    });
    return route.fulfill({ status: 202, json: { id } });
  });
  await page.route("**/v1/estimate", (route) =>
    route.fulfill({
      json: {
        ready: true,
        diagnostics: [],
        steps: [],
        output_bytes: null,
        temp_bytes: null,
        memory_bytes: null,
        download_bytes: null,
        uncertainty: [],
        // Server detects CRAM content inside sample.bam and returns the exact unindex targets.
        removal_targets: ["sample.bam.crai", "sample.crai", "sample.bam.bai", "sample.bam.csi"],
      },
    })
  );
  await page.route("**/v1/system", (route) =>
    route.fulfill({ json: { architecture: "arm64", logical_cpus: 8, memory_bytes: 16e9, gpu: null } })
  );
  await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) =>
    route.fulfill({ json: { jobs: [...jobs.values()] } })
  );
  await page.route(/\/(?:v1|api\/next)\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) => {
    const id = new URL(route.request().url()).pathname.split("/").at(-1);
    const job = jobs.get(id);
    return job
      ? route.fulfill({ json: job })
      : route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } });
  });

  const strip = page.getByRole("region", { name: "Tool actions" });
  const runButton = strip.getByRole("button", { name: "Remove alignment index", exact: true });
  await triggerDebouncedEstimate(
    page,
    url,
    () => page.goto(`${url}/next/task/indexes/${slugFor("fixture")}/${slugFor("alignment")}?op=reads%2Funindex`),
    { waitForReady: () => runButton.waitFor() }
  );
  // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
  await page
    .getByRole("region", { name: "Tool actions" })
    .getByRole("status")
    .filter({ hasText: /^Ready$/ })
    .waitFor();
  assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
  await runButton.click();

  const dialog = page.getByRole("dialog", { name: "Confirm: Remove alignment index" }); // locator-guard: dynamic — confirmation title composed with the tool action
  await dialog.waitFor();
  assert.equal(submissions.length, 0);
  const dialogText = await dialog.innerText();
  for (const expected of [samplePath, "sample.bam.crai", "sample.crai", "sample.bam.bai", "sample.bam.csi"]) {
    assert.ok(
      dialogText.includes(expected),
      `Expected confirmation dialog to include "${expected}", got: ${dialogText}`
    );
  }
  for (const unexpected of ["sample.bai", "sample.csi"]) {
    assert.equal(
      dialogText.includes(unexpected),
      false,
      `Confirmation dialog must not fabricate "${unexpected}" from the .bam extension: ${dialogText}`
    );
  }
  const cancelButton = dialog.getByRole("button", { name: "Cancel", exact: true });
  assert.equal(await cancelButton.evaluate((node) => node === document.activeElement), true);

  // Cancelling closes the dialog without submitting any job.
  await cancelButton.click();
  await dialog.waitFor({ state: "hidden" });
  assert.equal(submissions.length, 0);

  // Escape also dismisses without submitting any job.
  await runButton.click();
  await dialog.waitFor();
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  assert.equal(submissions.length, 0);

  // Confirming submits the job once with the selected input.
  await runButton.click();
  await dialog.waitFor();
  await dialog.getByRole("button", { name: "Remove alignment index", exact: true }).click();
  await dialog.waitFor({ state: "hidden" });
  await strip.getByRole("status").getByText("Done", { exact: true }).waitFor();
  assert.equal(submissions.length, 1);
  assert.equal(submissions[0].body.input, samplePath);

  // Run again on a destructive op also requires confirmation; cancelling submits nothing.
  await strip.getByRole("button", { name: "Run again", exact: true }).click();
  await dialog.waitFor();
  assert.equal(submissions.length, 1);
  await cancelButton.click();
  await dialog.waitFor({ state: "hidden" });
  assert.equal(submissions.length, 1);
  await assertMainFits(page);
});

test(
  "#2282: compatibility strip and advanced options show humanised labels without raw identifiers",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    const operation = {
      summary: "Fixture operation",
      certification: "Tested",
      command: "fixture",
      op: "reads/align",
      kind: "job",
      params: {
        properties: {
          r1: { type: "string", format: "path" },
          platform: {
            type: "string",
            enum: ["illumina", "dnbseq", "ultima", "pacbio", "hifi", "clr", "ont", "nanopore"],
            description: "Sequencing platform (default: illumina).",
          },
          future_flag: {
            type: "boolean",
            "x-ui-label": "Future flag",
            "x-ui-help": "Raw CLI help with ``future_flag`` and None.",
          },
        },
      },
    };
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [operation] } }));
    await page.route("**/v1/ops/reads/align", (route) => route.fulfill({ json: operation }));
    await page.goto(`${url}/next/task/align?tool=align`);

    const compat = page.getByRole("region", { name: "Input compatibility" });
    await compat
      .getByText("Illumina, DNBSEQ, Ultima, PacBio HiFi, PacBio CLR, and Oxford Nanopore", { exact: true }) // locator-guard: dynamic — assembled from fixture values and UI strings
      .waitFor();
    assert.doesNotMatch(await compat.innerText(), /\b(?:illumina|dnbseq|ultima|pacbio|hifi|clr|ont|nanopore)\b/);

    await page.getByText("All options", { exact: true }).click();
    const platformSelect = page.getByRole("combobox", { name: "Sequencing platform" });
    await platformSelect.waitFor();
    const optionLabels = await platformSelect.locator("option").allInnerTexts();
    assert.ok(optionLabels.includes("Oxford Nanopore"));
    assert.ok(optionLabels.includes("PacBio HiFi"));
    assert.ok(optionLabels.includes("PacBio CLR"));
    assert.ok(!optionLabels.includes("ont"));
    assert.ok(!optionLabels.includes("nanopore"));
    assert.equal(await page.getByText("Sequencing platform (default: illumina).").count(), 0); // locator-guard: dynamic — assert fixture schema help stays hidden
    assert.equal(await page.getByText(/Raw CLI help/).count(), 0);
    await page.getByRole("combobox", { name: "Option", exact: true }).waitFor();
    await assertMainFits(page);
  }
);

test(
  "#2238: removing AADR 2M after an uncertain ToolForm submission blocks replay with the readiness prompt until reinstalled",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.clock.install();
    let aadrState = "installed";
    let lookupStatus = 503;
    const jobList = [];
    const estimates = [];
    const attempts = [];
    await page.route("**/api/next/references", (route) =>
      route.fulfill({ json: microarrayReferencesFixture(aadrState) })
    );
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => route.fulfill({ json: { jobs: jobList } }));
    await page.route(/\/(?:v1|api\/next)\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      const found = jobList.find((item) => item.id === id);
      if (found) return route.fulfill({ json: found });
      return lookupStatus === 404
        ? route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
        : route.fulfill({ status: 503, json: {} });
    });
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [microarrayOpFixture] } }));
    await page.route("**/v1/ops/microarray/make", (route) => {
      if (route.request().method() !== "POST") return route.fulfill({ json: microarrayOpFixture });
      const id = route.request().headers()["x-wgse-job-id"];
      attempts.push({ id, body: route.request().postDataJSON() });
      if (attempts.length === 1) return route.abort();
      jobList.push({
        id,
        op: "microarray/make",
        status: "succeeded",
        created: "2026-01-01T00:05:00Z",
        finished: "2026-01-01T00:05:05Z",
      });
      return route.fulfill({ status: 202, json: { id } });
    });
    await page.route("**/v1/estimate", (route) => {
      const body = route.request().postDataJSON();
      estimates.push({ aadrState, formats: body?.params?.formats });
      return route.fulfill({ json: { ready: true, steps: [], diagnostics: [], uncertainty: [] } });
    });

    await page.goto(`${url}/next/task/microarray?tool=microarray`);
    const formats = page.getByRole("group", { name: "Which files" });
    const aadr2m = formats.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.and(page.locator(":enabled")).waitFor();
    await formats.getByRole("button", { name: "Select none" }).click();
    await formats.getByRole("checkbox", { name: "23andMe · v5", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.check();
    const input = page.locator("#tool-field-input");
    await triggerDebouncedEstimate(page, url, () => input.fill("/allowed/sample.bam"));

    const strip = page.getByRole("region", { name: "Tool actions" });
    const start = strip.getByRole("button", { name: "Make microarray files", exact: true });
    await start.and(page.locator(":enabled")).click();

    const findJob = strip.getByRole("button", { name: "Find submitted job", exact: true });
    await findJob.waitFor();
    assert.equal(attempts.length, 1);
    assert.equal(attempts[0].body.formats, "23andme_v5,aadr_2m");

    // Remove AADR 2M, then look up the job and receive unknown_job.
    aadrState = "missing";
    jobList.push({
      id: "aadr-delete-tool-2238",
      op: "ref/remove",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:01:00Z",
      finished: "2026-01-01T00:01:05Z",
    });
    await advanceJobPoll(page, url, "/api/next/jobs", 5_000);
    await formats.getByText(/AADR formats \(HO, 1240K, 2M\) are unavailable until/).waitFor();
    lookupStatus = 404;
    await findJob.click();

    const resend = strip.getByRole("button", { name: "Try again", exact: true });
    await resend.waitFor();
    const formatsError = page.locator("#tool-field-formats-error");
    await formatsError.waitFor();
    assert.match(await formatsError.innerText(), /Needs the AADR SNP panels/);
    assert.equal(await resend.isDisabled(), true);
    assert.equal(await findJob.isDisabled(), false);
    assert.equal(await formats.getByRole("button", { name: "Install AADR SNP panels…" }).isDisabled(), false);
    assert.equal(await input.isDisabled(), true);
    assert.equal(await input.inputValue(), "/allowed/sample.bam");
    assert.equal(attempts.length, 1);
    assert.equal(estimates.filter((entry) => entry.aadrState === "missing").length, 0);

    // Reinstalling AADR 2M clears the error and re-enables replay.
    aadrState = "installed";
    jobList.push({
      id: "aadr-reinstall-tool-2238",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:02:00Z",
      finished: "2026-01-01T00:02:05Z",
    });
    await advanceJobPoll(page, url, "/api/next/jobs", 5_000);
    await formatsError.waitFor({ state: "hidden" });
    await resend.and(page.locator(":enabled")).waitFor();

    // Silent panel removal right before clicking replay is still caught and blocked before launch.
    aadrState = "missing";
    await resend.click();
    await formatsError.waitFor();
    assert.equal(await resend.isDisabled(), true);
    assert.equal(attempts.length, 1);

    // Restore AADR 2M and resend using the original job ID and saved settings.
    aadrState = "installed";
    jobList.push({
      id: "aadr-reinstall-tool-2238-b",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:03:00Z",
      finished: "2026-01-01T00:03:05Z",
    });
    await advanceJobPoll(page, url, "/api/next/jobs", 5_000);
    await formatsError.waitFor({ state: "hidden" });
    await resend.and(page.locator(":enabled")).click();
    await strip.getByRole("status").getByText("Done", { exact: true }).waitFor();
    assert.deepEqual(attempts, [attempts[0], attempts[0]]);
  }
);

test(
  "#2238: overlapping microarray inventory refresh blocks ToolForm replay when a slow read reports AADR 2M missing",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.clock.install();
    let aadrState = "installed";
    let holdSlowRead = false;
    let slowReadStartedResolve;
    const slowReadStarted = new Promise((resolve) => {
      slowReadStartedResolve = resolve;
    });
    let releaseSlowRead;
    let referencesCount = 0;
    const jobList = [];
    const attempts = [];
    await page.route("**/api/next/references", async (route) => {
      referencesCount += 1;
      if (holdSlowRead) {
        holdSlowRead = false;
        slowReadStartedResolve();
        await new Promise((resolve) => {
          releaseSlowRead = resolve;
        });
      }
      return route.fulfill({ json: microarrayReferencesFixture(aadrState) });
    });
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => route.fulfill({ json: { jobs: jobList } }));
    await page.route(/\/(?:v1|api\/next)\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) =>
      route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
    );
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [microarrayOpFixture] } }));
    await page.route("**/v1/ops/microarray/make", (route) => {
      if (route.request().method() !== "POST") return route.fulfill({ json: microarrayOpFixture });
      const id = route.request().headers()["x-wgse-job-id"];
      attempts.push({ id, body: route.request().postDataJSON() });
      if (attempts.length === 1) return route.abort();
      return route.fulfill({ status: 202, json: { id } });
    });
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ready: true, steps: [], diagnostics: [], uncertainty: [] } })
    );

    await page.goto(`${url}/next/task/microarray?tool=microarray`);
    const formats = page.getByRole("group", { name: "Which files" });
    const aadr2m = formats.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.and(page.locator(":enabled")).waitFor();
    await formats.getByRole("button", { name: "Select none" }).click();
    await formats.getByRole("checkbox", { name: "23andMe · v5", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.check();
    await triggerDebouncedEstimate(page, url, () => page.locator("#tool-field-input").fill("/allowed/sample.bam"));

    const strip = page.getByRole("region", { name: "Tool actions" });
    await strip
      .getByRole("button", { name: "Make microarray files", exact: true })
      .and(page.locator(":enabled"))
      .click();
    const resend = strip.getByRole("button", { name: "Try again", exact: true });
    await resend.and(page.locator(":enabled")).waitFor();
    assert.equal(attempts.length, 1);

    // Start a slow background inventory read that will report AADR 2M missing, then click Replay before it settles.
    holdSlowRead = true;
    aadrState = "missing";
    jobList.push({
      id: "aadr-delete-overlap-2238",
      op: "ref/remove",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:01:00Z",
      finished: "2026-01-01T00:01:05Z",
    });
    await advanceJobPoll(page, url, "/api/next/jobs", 5_000);
    await slowReadStarted;
    const countAtClick = referencesCount;
    await resend.click();
    assert.equal(attempts.length, 1);

    // Releasing the slow read must block replay rather than launching against cached AADR availability.
    releaseSlowRead();
    const formatsError = page.locator("#tool-field-formats-error");
    await formatsError.waitFor();
    assert.match(await formatsError.innerText(), /Needs the AADR SNP panels/);
    assert.equal(await resend.isDisabled(), true);
    assert.equal(attempts.length, 1);
    assert.ok(referencesCount >= countAtClick + 1);
  }
);

test(
  "#2238: failed microarray inventory refresh after AADR 2M removal blocks ToolForm replay with a retry action",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.clock.install();
    let aadrState = "installed";
    let failReferences = false;
    const jobList = [];
    const estimates = [];
    const attempts = [];
    await page.route("**/api/next/references", (route) => {
      if (failReferences) return route.fulfill({ status: 503, json: { error: "inventory unavailable" } });
      return route.fulfill({ json: microarrayReferencesFixture(aadrState) });
    });
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => route.fulfill({ json: { jobs: jobList } }));
    await page.route(/\/(?:v1|api\/next)\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      const found = jobList.find((item) => item.id === id);
      if (found) return route.fulfill({ json: found });
      return route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } });
    });
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [microarrayOpFixture] } }));
    await page.route("**/v1/ops/microarray/make", (route) => {
      if (route.request().method() !== "POST") return route.fulfill({ json: microarrayOpFixture });
      const id = route.request().headers()["x-wgse-job-id"];
      attempts.push({ id, body: route.request().postDataJSON() });
      if (attempts.length === 1) return route.abort();
      jobList.push({
        id,
        op: "microarray/make",
        status: "succeeded",
        created: "2026-01-01T00:05:00Z",
        finished: "2026-01-01T00:05:05Z",
      });
      return route.fulfill({ status: 202, json: { id } });
    });
    await page.route("**/v1/estimate", (route) => {
      estimates.push(route.request().postDataJSON()?.params?.formats);
      return route.fulfill({ json: { ready: true, steps: [], diagnostics: [], uncertainty: [] } });
    });

    await page.goto(`${url}/next/task/microarray?tool=microarray`);
    const formats = page.getByRole("group", { name: "Which files" });
    const aadr2m = formats.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.and(page.locator(":enabled")).waitFor();
    await formats.getByRole("button", { name: "Select none" }).click();
    await formats.getByRole("checkbox", { name: "23andMe · v5", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.check();
    const input = page.locator("#tool-field-input");
    await triggerDebouncedEstimate(page, url, () => input.fill("/allowed/sample.bam"));

    const strip = page.getByRole("region", { name: "Tool actions" });
    await strip
      .getByRole("button", { name: "Make microarray files", exact: true })
      .and(page.locator(":enabled"))
      .click();
    const findJob = strip.getByRole("button", { name: "Find submitted job", exact: true });
    const resend = strip.getByRole("button", { name: "Try again", exact: true });
    await resend.and(page.locator(":enabled")).waitFor();
    assert.equal(attempts.length, 1);

    // Panel is removed and the inventory read fails; replay must block with a retry action even though /v1/estimate passes.
    aadrState = "missing";
    failReferences = true;
    const estimatesBeforeClick = estimates.length;
    await resend.click();

    const formatsError = page.locator("#tool-field-formats-error");
    await formatsError.waitFor();
    assert.match(await formatsError.innerText(), /Couldn’t check installed data\. Try again\./);
    assert.equal(await resend.isDisabled(), true);
    assert.equal(await findJob.isDisabled(), false);
    assert.equal(await input.isDisabled(), true);
    assert.equal(await input.inputValue(), "/allowed/sample.bam");
    assert.equal(attempts.length, 1);
    assert.equal(estimates.length, estimatesBeforeClick);

    const retry = formats.getByRole("button", { name: "Try again", exact: true });
    await retry.and(page.locator(":enabled")).waitFor();

    // Retrying once inventory is reachable reveals the removed panel and keeps replay blocked.
    failReferences = false;
    await retry.click();
    await formats.getByRole("button", { name: "Install AADR SNP panels…" }).and(page.locator(":enabled")).waitFor();
    assert.match(await formatsError.innerText(), /Needs the AADR SNP panels/);
    assert.equal(await retry.count(), 0);
    assert.equal(await resend.isDisabled(), true);
    assert.equal(attempts.length, 1);

    // Restoring AADR 2M clears the error and replays the original saved job ID and settings.
    aadrState = "installed";
    jobList.push({
      id: "aadr-reinstall-tool-after-fail-2238",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:02:00Z",
      finished: "2026-01-01T00:02:05Z",
    });
    await advanceJobPoll(page, url, "/api/next/jobs", 5_000);
    await formatsError.waitFor({ state: "hidden" });
    await resend.and(page.locator(":enabled")).click();
    await strip.getByRole("status").getByText("Done", { exact: true }).waitFor();
    assert.deepEqual(attempts, [attempts[0], attempts[0]]);
  }
);

test(
  "#2375: a tool whose online-only files changed after approval checks again and shows the new list",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    await coverageFixture(page);
    await page.clock.install();
    const shown = "a".repeat(64);
    const current = "b".repeat(64);
    let files = ["/allowed/reads.bam"];
    const offline = (path) => ({
      code: "input_online_only",
      field: "input",
      severity: "warning",
      message: `Make ${path.split("/").at(-1)} available on this device first.`,
      path,
    });
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: {
          ...ready,
          diagnostics: files.map(offline),
          online_only_digest: files.length > 1 ? current : shown,
          online_only_references: files.length > 1 ? ["manifest.json"] : [],
        },
      })
    );
    const submissions = [];
    const jobs = new Map();
    const coverageSubmitRoute = new RegExp(`/v1/ops/${coverage.replace("/", "\\/")}\\?.*$`);
    await page.route(coverageSubmitRoute, (route) => {
      assert.equal(route.request().postDataJSON()?.quick, true);
      const query = new URL(route.request().url()).searchParams;
      submissions.push(query.get("online_only_digest"));
      if (query.get("online_only_digest") !== current) {
        // The index went online-only, and a manifest left the reference unconfirmed (#2411),
        // after the person approved the BAM alone.
        files = ["/allowed/reads.bam", "/allowed/reads.bam.bai"];
        return route.fulfill({
          status: 409,
          json: {
            error: { code: "file_online_only", message: "The online-only files changed since they were approved." },
            online_only: { files: ["reads.bam", "reads.bam.bai"], references: ["manifest.json"], digest: current },
          },
        });
      }
      const created = new Date().toISOString();
      const job = { id: "sample-1", op: coverage, status: "running", started: created, created };
      jobs.set(job.id, job);
      return route.fulfill({ status: 202, json: job });
    });
    await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [...jobs.values()] } }));
    await page.route(/\/v1\/jobs\/sample-1(?:\?.*)?$/, (route) => route.fulfill({ json: jobs.get("sample-1") }));

    const strip = page.getByRole("region", { name: "Tool actions" });
    await triggerDebouncedEstimate(page, url, () => page.goto(`${url}${coverageUrl}`), {
      waitForReady: () => strip.getByRole("button", { name: "Estimate coverage", exact: true }).waitFor(),
    });
    await page.getByRole("status").filter({ hasText: "Make reads.bam available on this device first." }).waitFor();
    await strip.getByRole("button", { name: "Estimate coverage", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await dialog.getByText(/reads\.bam/).waitFor();
    assert.equal(await dialog.getByText(/reads\.bam\.bai/).count(), 0);
    const changed = dialog.getByText(
      "The online-only files or the unconfirmed reference changed since you approved them. Review them again."
    );
    assert.equal(await changed.count(), 0);
    const reference = dialog.getByText(/couldn't be confirmed because of manifest\.json/);
    assert.equal(await reference.count(), 0);
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await dialog.getByText(/reads\.bam\.bai/).waitFor();
    // #2411: the dialog shown again says why and names the reference it also approves.
    await changed.waitFor();
    await reference.waitFor();
    assert.deepEqual(submissions, [shown]);
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await strip.getByRole("status").getByText("Running", { exact: true }).waitFor();
    assert.deepEqual(submissions, [shown, current]);
  }
);

test(
  "#2376: after recovering an uncertain dry run, Start runs a fresh normal check and submits the real job",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.clock.install();
    const op = "annotate/chain";
    const operation = {
      summary: "Fixture operation",
      certification: "Tested",
      command: "fixture",
      op,
      kind: "job",
      params: {
        required: ["vcf_input"],
        properties: {
          vcf_input: { type: "string", format: "path" },
          annotations: { type: "string", default: "clinvar,revel" },
          dry_run: { type: "boolean", default: false },
        },
      },
    };
    const jobList = [];
    const estimates = [];
    const attempts = [];
    const realSubmissionRecorded = Promise.withResolvers();
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          ui: "next",
          path: "/fixture/config.toml",
          target: "/fixture/config.toml",
          workspace: "/fixture",
          bundleWorkspace: "/fixture/app",
          network: { consent: "accepted", mode: "off", detectedCost: "unknown", allowUpdateChecks: false },
          values: { keep_awake: false },
        },
      })
    );
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => route.fulfill({ json: { jobs: jobList } }));
    await page.route(/\/(?:v1|api\/next)\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      const found = jobList.find((item) => item.id === id);
      if (found) return route.fulfill({ json: found });
      return route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } });
    });
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [operation] } }));
    await page.route(`**/v1/ops/${op}`, (route) => {
      if (route.request().method() !== "POST") return route.fulfill({ json: operation });
      const id = route.request().headers()["x-wgse-job-id"];
      const body = route.request().postDataJSON();
      attempts.push({ id, body });
      if (attempts.length === 3) realSubmissionRecorded.resolve();
      if (attempts.length === 1) return route.abort();
      jobList.push({
        id,
        op,
        status: "succeeded",
        created: "2026-01-01T00:05:00Z",
        finished: "2026-01-01T00:05:05Z",
      });
      return route.fulfill({ status: 202, json: { id } });
    });
    await page.route("**/v1/estimate", (route) => {
      const body = route.request().postDataJSON();
      estimates.push({ afterAttempts: attempts.length, params: body?.params });
      return route.fulfill({ json: { ready: true, steps: [], diagnostics: [], uncertainty: [] } });
    });

    await page.goto(`${url}/next/task/annotation-chain`);
    await page.getByRole("textbox", { name: "Variant file" }).fill("/fixture/calls.vcf.gz");
    await triggerDebouncedEstimate(page, url, () =>
      page.getByRole("checkbox", { name: /Export GTEx associations last/ }).check()
    );

    const strip = page.getByRole("region", { name: "Tool actions" });
    const dryRun = strip.getByRole("button", { name: "Dry run", exact: true });
    const start = strip.getByRole("button", { name: "Run chain", exact: true });
    await dryRun.and(page.locator(":enabled")).click();

    const resend = strip.getByRole("button", { name: "Try again", exact: true });
    await resend.and(page.locator(":enabled")).waitFor();
    assert.equal(attempts.length, 1);
    assert.equal(attempts[0].body.dry_run, true);
    assert.equal(attempts[0].body.vcf_input, "/fixture/calls.vcf.gz");
    assert.equal(attempts[0].body.annotations, "clinvar,revel,gtex");

    await resend.click();
    await page.getByRole("link", { name: "View dry run", exact: true }).waitFor();
    // #2907 D5: dry-run identity and live status remain distinct from saved results.
    const dryReceipt = page.getByRole("region", { name: "Dry-run receipt", exact: true });
    assert.equal(await dryReceipt.getByRole("heading", { name: "Dry run", exact: true }).count(), 1);
    await dryReceipt.getByRole("status").filter({ hasText: "Succeeded" }).waitFor();
    assert.equal(await dryReceipt.getByRole("status").innerText(), "Succeeded");
    assert.equal(await dryReceipt.getByText("Result saved", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 D5 removed duplicate label regression
    assert.equal(attempts.length, 2);
    assert.deepEqual(attempts[1], attempts[0]);

    const realSubmission = page.waitForRequest(
      (request) => request.url().endsWith(`/v1/ops/${op}`) && request.method() === "POST"
    );
    void realSubmission.catch(() => undefined);
    await start.and(page.locator(":enabled")).click();
    await realSubmission;
    await realSubmissionRecorded.promise;
    assert.equal(attempts.length, 3);
    assert.notEqual(attempts[2].id, attempts[0].id);
    assert.notEqual(attempts[2].body.dry_run, true);
    assert.equal(attempts[2].body.vcf_input, "/fixture/calls.vcf.gz");
    assert.equal(attempts[2].body.annotations, "clinvar,revel,gtex");
    assert.ok(
      estimates.some((entry) => entry.afterAttempts === 2 && entry.params?.dry_run !== true),
      `expected a fresh non-dry-run estimate after replay, got ${JSON.stringify(estimates)}`
    );
    await strip.getByRole("link", { name: "View result", exact: true }).waitFor();
  }
);

test(
  "#2376 + #2375: dry-run recovery and subsequent Start carry updated online-only approval digests",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.clock.install();
    const op = "annotate/chain";
    const operation = {
      summary: "Fixture operation",
      certification: "Tested",
      command: "fixture",
      op,
      kind: "job",
      params: {
        required: ["vcf_input"],
        properties: {
          vcf_input: { type: "string", format: "path" },
          annotations: { type: "string", default: "clinvar,revel" },
          dry_run: { type: "boolean", default: false },
        },
      },
    };
    const shown = "a".repeat(64);
    const current = "b".repeat(64);
    let files = ["/fixture/calls.vcf.gz"];
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          ui: "next",
          path: "/fixture/config.toml",
          target: "/fixture/config.toml",
          workspace: "/fixture",
          bundleWorkspace: "/fixture/app",
          network: { consent: "accepted", mode: "off", detectedCost: "unknown", allowUpdateChecks: false },
          values: { keep_awake: false },
        },
      })
    );
    const offline = (path) => ({
      code: "input_online_only",
      field: "vcf_input",
      severity: "warning",
      message: `Make ${path.split("/").at(-1)} available on this device first.`,
      path,
    });
    const jobList = [];
    const attempts = [];
    const realSubmissionRecorded = Promise.withResolvers();
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => route.fulfill({ json: { jobs: jobList } }));
    await page.route(/\/(?:v1|api\/next)\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      const found = jobList.find((item) => item.id === id);
      if (found) return route.fulfill({ json: found });
      return route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } });
    });
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [operation] } }));
    const matchesOperation = (url) => url.pathname === `/v1/ops/${op}`;
    await page.route(matchesOperation, (route) => {
      if (route.request().method() !== "POST") return route.fulfill({ json: operation });
      const query = new URL(route.request().url()).searchParams;
      const id = route.request().headers()["x-wgse-job-id"];
      const body = route.request().postDataJSON();
      const digest = query.get("online_only_digest");
      attempts.push({ id, body, digest, allow: query.get("allow_online_only") });
      if (attempts.length === 4) realSubmissionRecorded.resolve();
      if (attempts.length === 1) return route.abort();
      if (digest !== current) {
        files = ["/fixture/calls.vcf.gz", "/fixture/calls.vcf.gz.tbi"];
        return route.fulfill({
          status: 409,
          json: {
            error: { code: "file_online_only", message: "The online-only files changed since they were approved." },
            online_only: { files: ["calls.vcf.gz", "calls.vcf.gz.tbi"], digest: current },
          },
        });
      }
      jobList.push({
        id,
        op,
        status: "succeeded",
        created: "2026-01-01T00:05:00Z",
        finished: "2026-01-01T00:05:05Z",
      });
      return route.fulfill({ status: 202, json: { id } });
    });
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: {
          ready: true,
          steps: [],
          diagnostics: files.map(offline),
          uncertainty: [],
          online_only_digest: files.length > 1 ? current : shown,
        },
      })
    );

    await page.goto(`${url}/next/task/annotation-chain`);
    await triggerDebouncedEstimate(page, url, () =>
      page.getByRole("textbox", { name: "Variant file" }).fill("/fixture/calls.vcf.gz")
    );
    await page.getByRole("status").filter({ hasText: "Make calls.vcf.gz available on this device first." }).waitFor();

    const strip = page.getByRole("region", { name: "Tool actions" });
    const dryRun = strip.getByRole("button", { name: "Dry run", exact: true });
    const start = strip.getByRole("button", { name: "Run chain", exact: true });
    await dryRun.and(page.locator(":enabled")).click();

    const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await dialog.getByText(/calls\.vcf\.gz/).waitFor();
    await dialog.getByRole("button", { name: "Download and continue" }).click();

    const resend = strip.getByRole("button", { name: "Try again", exact: true });
    await resend.and(page.locator(":enabled")).waitFor();
    assert.equal(attempts.length, 1);
    assert.equal(attempts[0].digest, shown);
    assert.equal(attempts[0].body.dry_run, true);

    // Replay with the old digest gets 409 file_online_only, re-checks, and prompts with the new list.
    await resend.click();
    await dialog.getByText(/calls\.vcf\.gz\.tbi/).waitFor();
    assert.equal(attempts.length, 2);
    assert.equal(attempts[1].id, attempts[0].id);
    assert.equal(attempts[1].digest, shown);

    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await page.getByRole("link", { name: "View dry run", exact: true }).waitFor();
    assert.equal(attempts.length, 3);
    assert.equal(attempts[2].id, attempts[0].id);
    assert.equal(attempts[2].digest, current);
    assert.equal(attempts[2].body.dry_run, true);

    const realSubmission = page.waitForRequest(
      (request) => request.url().includes(`/v1/ops/${op}`) && request.method() === "POST"
    );
    void realSubmission.catch(() => undefined);
    await start.and(page.locator(":enabled")).click();
    await realSubmission;
    await realSubmissionRecorded.promise;
    assert.equal(attempts.length, 4);
    assert.notEqual(attempts[3].id, attempts[0].id);
    assert.notEqual(attempts[3].body.dry_run, true);
    assert.equal(attempts[3].allow, "1");
    assert.equal(attempts[3].digest, current);
    await strip.getByRole("link", { name: "View result", exact: true }).waitFor();
  }
);

test(
  "#2411: a library file confirmed before the check asks again once the check adds an unconfirmed reference",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    await coverageFixture(page, { status: "online_only" });
    const digest = "c".repeat(64);
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ...ready, online_only_digest: digest, online_only_references: ["manifest.json"] } })
    );
    const submissions = [];
    const jobs = new Map();
    const coverageSubmitRoute = new RegExp(`/v1/ops/${coverage.replace("/", "\\/")}\\?.*$`);
    await page.route(coverageSubmitRoute, (route) => {
      assert.equal(route.request().postDataJSON()?.quick, true);
      submissions.push(new URL(route.request().url()).searchParams.get("online_only_digest"));
      const created = new Date().toISOString();
      const job = { id: "sample-1", op: coverage, status: "running", started: created, created };
      jobs.set(job.id, job);
      return route.fulfill({ status: 202, json: job });
    });
    await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [...jobs.values()] } }));
    await page.route(/\/v1\/jobs\/sample-1(?:\?.*)?$/, (route) => route.fulfill({ json: jobs.get("sample-1") }));

    await page.goto(`${url}${coverageUrl}`);
    const strip = page.getByRole("region", { name: "Tool actions" });
    await page.getByRole("status").filter({ hasText: "Make reads.bam available on this device first." }).waitFor();
    // The library already marks the BAM online-only, so the person confirms it before any check names a reference.
    await strip.getByRole("button", { name: "Check inputs", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await dialog.getByText(/reads\.bam/).waitFor();
    const reference = dialog.getByText(/couldn't be confirmed because of manifest\.json/);
    assert.equal(await reference.count(), 0);
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    const start = strip.getByRole("button", { name: "Estimate coverage", exact: true });
    await start.and(page.locator(":enabled")).click();
    // The check's digest also approves manifest.json, so Run asks again and names it before submitting.
    await reference.waitFor();
    assert.deepEqual(submissions, []);
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await strip.getByRole("status").getByText("Running", { exact: true }).waitFor();
    assert.deepEqual(submissions, [digest]);
  }
);

test(
  "#2411: a recheck that swaps the unconfirmed reference behind the same name asks again before Run",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    await coverageFixture(page);
    await page.clock.install();
    // The first check found /one/manifest.json, the recheck /two/manifest.json: both show as manifest.json.
    const digests = ["d".repeat(64), "e".repeat(64)];
    let checks = 0;
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: {
          ...ready,
          diagnostics: [
            {
              code: "input_online_only",
              field: "input",
              severity: "warning",
              message: "Make reads.bam available on this device first.",
              path: "/allowed/reads.bam",
            },
          ],
          online_only_digest: digests[Math.min(checks++, 1)],
          online_only_references: ["manifest.json"],
        },
      })
    );
    const submissions = [];
    const jobs = new Map();
    const coverageSubmitRoute = new RegExp(`/v1/ops/${coverage.replace("/", "\\/")}\\?.*$`);
    await page.route(coverageSubmitRoute, (route) => {
      assert.equal(route.request().postDataJSON()?.quick, true);
      submissions.push(new URL(route.request().url()).searchParams.get("online_only_digest"));
      const created = new Date().toISOString();
      const job = { id: "sample-1", op: coverage, status: "running", started: created, created };
      jobs.set(job.id, job);
      return route.fulfill({ status: 202, json: job });
    });
    await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [...jobs.values()] } }));
    await page.route(/\/v1\/jobs\/sample-1(?:\?.*)?$/, (route) => route.fulfill({ json: jobs.get("sample-1") }));

    const strip = page.getByRole("region", { name: "Tool actions" });
    await triggerDebouncedEstimate(page, url, () => page.goto(`${url}${coverageUrl}`), {
      waitForReady: () => strip.getByRole("button", { name: "Estimate coverage", exact: true }).waitFor(),
    });
    await page.getByRole("status").filter({ hasText: "Make reads.bam available on this device first." }).waitFor();
    await strip.getByRole("button", { name: "Recheck", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
    const reference = dialog.getByText(/couldn't be confirmed because of manifest\.json/);
    await reference.waitFor();
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await dialog.waitFor({ state: "hidden" });
    const start = strip.getByRole("button", { name: "Estimate coverage", exact: true });
    await start.and(page.locator(":enabled")).click();
    // The person approved the first manifest.json, not the one the recheck found.
    await reference.waitFor();
    assert.deepEqual(submissions, []);
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await strip.getByRole("status").getByText("Running", { exact: true }).waitFor();
    assert.equal(checks, 2);
    assert.deepEqual(submissions, [digests[1]]);
  }
);

test(
  "#2411: a file confirmed before the check runs once when the check names no unconfirmed reference",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    await coverageFixture(page, { status: "online_only" });
    const digest = "f".repeat(64);
    await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ...ready, online_only_digest: digest } }));
    const submissions = [];
    const jobs = new Map();
    const coverageSubmitRoute = new RegExp(`/v1/ops/${coverage.replace("/", "\\/")}\\?.*$`);
    await page.route(coverageSubmitRoute, (route) => {
      assert.equal(route.request().postDataJSON()?.quick, true);
      submissions.push(new URL(route.request().url()).searchParams.get("online_only_digest"));
      const created = new Date().toISOString();
      const job = { id: "sample-1", op: coverage, status: "running", started: created, created };
      jobs.set(job.id, job);
      return route.fulfill({ status: 202, json: job });
    });
    await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [...jobs.values()] } }));
    await page.route(/\/v1\/jobs\/sample-1(?:\?.*)?$/, (route) => route.fulfill({ json: jobs.get("sample-1") }));

    await page.goto(`${url}${coverageUrl}`);
    const strip = page.getByRole("region", { name: "Tool actions" });
    await strip.getByRole("button", { name: "Check inputs", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await strip.getByRole("button", { name: "Estimate coverage", exact: true }).and(page.locator(":enabled")).click();
    // The digest binds only the file the person already confirmed, so Run doesn't ask again.
    await strip.getByRole("status").getByText("Running", { exact: true }).waitFor();
    assert.deepEqual(submissions, [digest]);
  }
);

test(
  "#2411: replay recovery asks again when the recheck names a different unconfirmed reference set",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.clock.install();
    const op = "annotate/chain";
    const operation = {
      summary: "Fixture operation",
      certification: "Tested",
      command: "fixture",
      op,
      kind: "job",
      params: {
        required: ["vcf_input"],
        properties: {
          vcf_input: { type: "string", format: "path" },
          dry_run: { type: "boolean", default: false },
        },
      },
    };
    const shown = "a".repeat(64);
    const current = "b".repeat(64);
    const jobList = [];
    const attempts = [];
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => route.fulfill({ json: { jobs: jobList } }));
    await page.route(/\/(?:v1|api\/next)\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) => {
      const found = jobList.find((item) => item.id === new URL(route.request().url()).pathname.split("/").at(-1));
      if (found) return route.fulfill({ json: found });
      return route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } });
    });
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [operation] } }));
    const matchesOperation = (url) => url.pathname === `/v1/ops/${op}`;
    await page.route(matchesOperation, (route) => {
      if (route.request().method() !== "POST") return route.fulfill({ json: operation });
      const id = route.request().headers()["x-wgse-job-id"];
      attempts.push({ id, digest: new URL(route.request().url()).searchParams.get("online_only_digest") });
      if (attempts.length === 1) return route.abort();
      const created = "2026-01-01T00:05:00Z";
      jobList.push({ id, op, status: "succeeded", created, finished: "2026-01-01T00:05:05Z" });
      return route.fulfill({ status: 202, json: { id } });
    });
    // After the uncertain dry run, the replay check finds a second manifest that left the reference unconfirmed.
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: {
          ...ready,
          diagnostics: [
            {
              code: "input_online_only",
              field: "vcf_input",
              severity: "warning",
              message: "Make calls.vcf.gz available on this device first.",
              path: "/fixture/calls.vcf.gz",
            },
          ],
          online_only_digest: attempts.length ? current : shown,
          online_only_references: attempts.length ? ["one.json", "two.json"] : ["one.json"],
        },
      })
    );

    await page.goto(`${url}/next/task/annotation-chain`);
    await triggerDebouncedEstimate(page, url, () =>
      page.getByRole("textbox", { name: "Variant file" }).fill("/fixture/calls.vcf.gz")
    );
    await page.getByRole("status").filter({ hasText: "Make calls.vcf.gz available on this device first." }).waitFor();
    const strip = page.getByRole("region", { name: "Tool actions" });
    await strip.getByRole("button", { name: "Dry run", exact: true }).and(page.locator(":enabled")).click();
    const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await dialog.getByText(/couldn't be confirmed because of one\.json/).waitFor();
    await dialog.getByRole("button", { name: "Download and continue" }).click();

    const resend = strip.getByRole("button", { name: "Try again", exact: true });
    await resend.and(page.locator(":enabled")).waitFor();
    assert.deepEqual(
      attempts.map(({ digest }) => digest),
      [shown]
    );
    // The person approved one.json alone, so the replay asks again and names two.json before resending.
    await resend.click();
    await dialog.getByText(/two\.json/).waitFor();
    assert.equal(attempts.length, 1);
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await page.getByRole("link", { name: "View dry run", exact: true }).waitFor();
    assert.equal(attempts.length, 2);
    assert.equal(attempts[1].id, attempts[0].id);
    assert.equal(attempts[1].digest, current);
  }
);

test(
  "#2682: Installed programs shows live progress while checking and settles cleanly with results",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          path: "/fixture/config.toml",
          target: "/fixture/config.toml",
          values: { keep_awake: false },
          workspace: "/fixture",
          bundleWorkspace: "/fixture/app",
          ui: "next",
          setupRevision: 1,
          network: { mode: "off", consent: "deferred", detectedCost: "unknown", allowUpdateChecks: false },
        },
      })
    );
    await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));

    // 1. One-shot JSON response: shows indeterminate progress indicator while checking, then settles cleanly.
    const releaseOneShot = Promise.withResolvers();
    t.after(() => releaseOneShot.resolve());
    await page.route("**/api/next/tools", async (route) => {
      await releaseOneShot.promise;
      return route.fulfill({
        json: {
          status: "ok",
          cliVersion: "0.16.1",
          tools: [
            { name: "samtools", group: "mandatory", status: "installed", version: "1.24" },
            { name: "bcftools", group: "mandatory", status: "installed", version: "1.25" },
            { name: "sniffles", group: "optional", status: "missing", environment: "pacbio", canInstall: true },
          ],
        },
      });
    });

    await page.goto(`${url}/next/programs`);
    const checkingStatus = page.getByRole("status").filter({ hasText: "Checking installed programs" });
    await checkingStatus.waitFor();
    const progressBar = checkingStatus.getByRole("progressbar", { name: "Checking installed programs…" });
    await progressBar.waitFor();
    assert.equal(await progressBar.getAttribute("value"), null, "Initial check renders an indeterminate progress bar");
    assert.equal(await page.getByRole("button", { name: "Check again", exact: true }).isDisabled(), true);

    releaseOneShot.resolve();
    const table = page.getByRole("table", { name: "Required and optional programs" });
    await table.waitFor();
    await checkingStatus.waitFor({ state: "hidden" });
    await table.getByRole("rowheader", { name: "samtools", exact: true }).waitFor();
    await table.getByRole("rowheader", { name: "bcftools", exact: true }).waitFor();

    // 2. Streaming NDJSON progress response on re-check: updates checked/total live and settles cleanly.
    await page.evaluate(() => {
      const originalFetch = globalThis.fetch.bind(globalThis);
      let controller;
      globalThis.__emitToolCheckChunk = (chunk) => controller.enqueue(new globalThis.TextEncoder().encode(chunk));
      globalThis.__closeToolCheckStream = () => controller.close();
      globalThis.fetch = (input, init) => {
        const href = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
        if (href.endsWith("/api/next/tools")) {
          const stream = new globalThis.ReadableStream({
            start(c) {
              controller = c;
            },
          });
          return Promise.resolve(
            new globalThis.Response(stream, {
              status: 200,
              headers: { "content-type": "application/x-ndjson; charset=utf-8" },
            })
          );
        }
        return originalFetch(input, init);
      };
    });

    await page.getByRole("button", { name: "Check again", exact: true }).click();
    await checkingStatus.waitFor();
    await page.evaluate(() => {
      globalThis.__emitToolCheckChunk(
        `${JSON.stringify({ type: "progress", checked: 11, total: 55, group: "optional", fraction: 0.2 })}\n`
      );
    });
    await checkingStatus.getByText("Checking installed programs (11 of 55)…", { exact: true }).waitFor(); // locator-guard: dynamic — fixture progress count
    await checkingStatus.getByText("20%", { exact: true }).waitFor(); // locator-guard: dynamic — fixture progress percent
    assert.equal(await progressBar.getAttribute("value"), "11");
    assert.equal(await progressBar.getAttribute("max"), "55");

    await page.evaluate(() => {
      globalThis.__emitToolCheckChunk(
        `${JSON.stringify({
          type: "complete",
          inventory: {
            status: "ok",
            cliVersion: "0.16.1",
            tools: [
              { name: "samtools", group: "mandatory", status: "installed", version: "1.24" },
              { name: "bcftools", group: "mandatory", status: "installed", version: "1.25" },
              { name: "minimap2", group: "optional", status: "installed", version: "2.31" },
            ],
          },
        })}\n`
      );
      globalThis.__closeToolCheckStream();
    });

    await checkingStatus.waitFor({ state: "hidden" });
    await table.getByRole("rowheader", { name: "minimap2", exact: true }).waitFor();
    await assertMainFits(page);
  }
);

test(
  "#2181: qc/multiqc swaps action, output, and saved job labels between full report and metrics-only modes",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    await withPage(browser, { viewport: { width: 1280, height: 900 } }, async (page) => {
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });
      const mqcJobs = [
        {
          id: "mqc-report-1",
          op: "qc/multiqc",
          status: "succeeded",
          created: "2026-12-01T00:00:00Z",
          finished: "2026-12-01T00:00:05Z",
          result: { outputs: [] },
        },
        {
          id: "mqc-metrics-1",
          op: "qc/multiqc",
          recipe_selector: "metrics",
          status: "succeeded",
          created: "2026-12-01T00:01:00Z",
          finished: "2026-12-01T00:01:02Z",
          result: { outputs: [] },
        },
      ];
      const multiqcDesc = {
        summary: "Fixture operation",
        certification: "Tested",
        command: "fixture",
        op: "qc/multiqc",
        kind: "job",
        params: {
          required: ["input"],
          properties: {
            input: { type: "string", format: "path" },
            metrics_only: { type: "boolean", default: false },
            force: { type: "boolean", default: false },
            outdir: { type: "string", format: "path" },
          },
        },
      };
      await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [multiqcDesc] } }));
      await page.route("**/v1/ops/qc/multiqc", (route) => route.fulfill({ json: multiqcDesc }));
      await page.route("**/v1/jobs?*", (route) => route.fulfill({ json: { jobs: mqcJobs } }));
      await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: mqcJobs } }));

      // Full-report mode starts with report action/output and Replace an existing report visible.
      await page.goto(`${url}/next/task/check?tool=multiqc`);
      const metricsToggle = page.getByRole("checkbox", { name: "Metrics files only", exact: true });
      const forceToggle = page.getByRole("checkbox", { name: "Replace an existing report", exact: true });
      await metricsToggle.waitFor();
      assert.equal(await metricsToggle.isChecked(), false);
      assert.equal(await page.getByRole("button", { name: "Build quality report", exact: true }).count(), 1);
      assert.equal(await page.getByText("MultiQC HTML report", { exact: true }).count(), 1);
      assert.equal(await forceToggle.count(), 1);

      // Toggling Metrics files only swaps action/output labels and hides force.
      await metricsToggle.click();
      await page.getByRole("button", { name: "Summarize quality metrics", exact: true }).waitFor();
      assert.equal(await page.getByRole("button", { name: "Build quality report", exact: true }).count(), 0);
      assert.equal(await page.getByText("Combined metrics", { exact: true }).count(), 1);
      assert.equal(await page.getByText("MultiQC HTML report", { exact: true }).count(), 0);
      assert.equal(await forceToggle.count(), 0);

      // Opening with selector=metrics pre-selects metrics-only labels immediately.
      await page.goto(`${url}/next/task/check?tool=multiqc&op=qc%2Fmultiqc&selector=metrics`);
      await page.getByRole("button", { name: "Summarize quality metrics", exact: true }).waitFor();
      assert.equal(await metricsToggle.isChecked(), true);
      assert.equal(await page.getByText("Combined metrics", { exact: true }).count(), 1);

      // Jobs list distinguishes saved full-report and metrics-only runs by title.
      await page.goto(`${url}/next/jobs`);
      await page.getByRole("link", { name: /Combined quality report/ }).waitFor();
      await page.getByRole("link", { name: /MultiQC metrics/ }).waitFor();
    });
  }
);
