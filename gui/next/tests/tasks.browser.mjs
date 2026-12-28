import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { assertMainFits, launchBrowser, settledBoundingBoxes, slugFor } from "./browser.mjs";
import { advancePoll } from "./poll-clock.mjs";
import { startPreview } from "./preview.mjs";

const path = { type: "string", format: "path" };
const job = (op, properties = {}) => ({
  summary: "Fixture operation",
  certification: "Tested",
  command: "fixture",
  op,
  kind: "job",
  params: { required: ["input"], properties: { input: path, ...properties } },
});
const variantJob = (op, properties = {}) => ({
  summary: "Fixture operation",
  certification: "Tested",
  command: "fixture",
  op,
  kind: "job",
  params: { properties: { vcf_input: path, ...properties } },
});
const ops = [
  job("inspect"),
  job("reads/repair"),
  job("vcf/repair"),
  job("reads/unsort"),
  job("reads/unindex"),
  variantJob("vcf/compress", { output: path }),
  variantJob("vcf/unindex"),
  job("reads/sort"),
  job("reads/index"),
  variantJob("vcf/sort"),
  variantJob("vcf/index"),
  job("qc/coverage", { quick: { type: "boolean" } }),
  job("reads/convert", { to: { type: "string", enum: ["cram", "bam", "fastq", "ubam"] }, ref: path }),
  job("microarray/make", { formats: { type: "string" } }),
  job("report/make"),
  job("annotate/clinvar"),
  job("methylation/pileup"),
  job("reads/basecall"),
  job("reads/realign"),
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "reads/align",
    kind: "job",
    params: { required: ["r1"], properties: { r1: path, r2: path, sample: { type: "string" } } },
  },
  job("health/paralogs"),
  job("health/target-cnv"),
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "reads/merge",
    kind: "job",
    params: { required: ["inputs"], properties: { inputs: { type: "array", items: path } } },
  },
  job("vcf/merge", { vcf_input: path }),
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "ancestry/relate",
    kind: "job",
    params: {
      required: ["inputs"],
      properties: { inputs: { type: "array", items: path }, require_pair: { type: "boolean" } },
    },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "vcf/trio",
    kind: "job",
    params: {
      required: ["proband", "mother", "father"],
      properties: { proband: path, mother: path, father: path },
    },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "consensus/compare",
    kind: "job",
    params: { required: ["input", "input2"], properties: { input: path, input2: path } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "consensus/phase",
    kind: "job",
    params: { required: ["input"], properties: { input: path, mother: path, father: path } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "lookup/variant",
    kind: "job",
    params: {
      required: ["input"],
      properties: {
        input: path,
        rsid: { type: "string" },
        gene: { type: "string" },
        locus: { type: "string" },
        sample: { type: "string" },
        gvcf: path,
        report: path,
        limit: { type: "integer", default: 50, minimum: 1 },
      },
    },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "vcf/compare",
    kind: "job",
    params: {
      required: ["callset"],
      properties: {
        callset: { type: "array", items: { type: "string" } },
        mode: { type: "string", enum: ["concordance", "shared", "unique"], default: "concordance" },
        include: { type: "array", items: { type: "string" } },
        exclude: { type: "array", items: { type: "string" } },
        region: { type: "string" },
        bed: path,
        table_format: { type: "string", enum: ["tsv", "parquet"], default: "tsv" },
        ref: path,
        reference_evidence: { type: "string", enum: ["none", "gvcf"], default: "none" },
        gvcf: { type: "array", items: { type: "string" } },
        atomize: { type: "boolean", default: false },
        emit_partition_vcfs: { type: "boolean", default: false },
        outdir: path,
      },
    },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "methylation/regions",
    kind: "job",
    params: {
      required: ["input", "ref", "build", "preset"],
      properties: {
        input: path,
        ref: path,
        build: { type: "string", enum: ["hg38", "t2t"] },
        preset: { type: "string", enum: ["promoters", "cpg-islands", "imprinted-dmrs"] },
        partition_hp: { type: "boolean", default: false },
        hydroxymethyl: { type: "boolean", default: false },
        table_format: { type: "string", enum: ["tsv", "parquet"], default: "tsv" },
        min_cpgs: { type: "integer", default: 3 },
        min_valid_calls: { type: "integer", default: 5 },
        outdir: path,
        upstream: { type: "integer", default: 2000 },
        downstream: { type: "integer", default: 500 },
        phase_blocks: path,
      },
    },
  },
  variantJob("annotate/gtex", { input: path, pairs: { type: "string" }, ref: path, outdir: path }),
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "reads/archive",
    kind: "job",
    params: { required: ["r1", "output"], properties: { r1: path, r2: path, output: path } },
  },
];

const gordon = {
  id: "person-gordon",
  name: "Gordon McDonald",
  files: [
    {
      id: "file-cram",
      name: "gordon.cram",
      location: "/fixture/gordon.cram",
      kind: "CRAM",
      build: "GRCh38",
      size_bytes: 20_000_000_000,
      status: "ready",
      readiness: { coordinate_sorted: true, index: "present" },
    },
  ],
};
const helen = {
  id: "person-helen",
  name: "Helen McDonald",
  files: [
    {
      id: "file-vcf",
      name: "helen.vcf.gz",
      location: "/fixture/helen.vcf.gz",
      kind: "VCF",
      build: "GRCh38",
      size_bytes: 400_000_000,
      status: "ready",
    },
  ],
};
const morgan = {
  id: "person-morgan",
  name: "Morgan Bell",
  files: [{ ...helen.files[0], id: "file-bcf", name: "morgan.bcf", location: "/fixture/morgan.bcf", kind: "BCF" }],
};
const morganSlug = `morgan-bell-${slugFor(morgan.id)}`;
const bcfSlug = `morgan-bcf-${slugFor(morgan.files[0].id)}`;
const gordonSlug = `gordon-mcdonald-${slugFor(gordon.id)}`;
const cramSlug = `gordon-cram-${slugFor("file-cram")}`;
const helenSlug = `helen-mcdonald-${slugFor(helen.id)}`;

async function triggerJobsPoll(page, getPollCount) {
  await advancePoll(page, getPollCount, /\/api\/next\/jobs(?:\?.*)?$/);
}

test("#2294: tasks triggerJobsPoll waits for held route delivery before checking the poll count", async (t) => {
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  const origin = "http://tasks-poll.test";
  const endpoint = `${origin}/api/next/jobs`;
  const held = Promise.withResolvers();
  t.after(held.resolve);
  let polls = 0;
  await page.route(`${origin}/`, (route) =>
    route.fulfill({ contentType: "text/html", body: "<main>Tasks poll fixture</main>" })
  );
  await page.route(endpoint, async (route) => {
    await held.promise;
    polls += 1;
    await route.fulfill({ json: { jobs: [] } });
  });
  await page.goto(`${origin}/`);
  await page.clock.install();
  // Release only when the helper awaits real delivery. Registering a response
  // listener alone must not let the fixture counter beat the assertion.
  const waitForResponse = page.waitForResponse.bind(page);
  page.waitForResponse = (...args) => {
    const response = waitForResponse(...args);
    return {
      then(resolve, reject) {
        held.resolve();
        return response.then(resolve, reject);
      },
      catch(reject) {
        return response.catch(reject);
      },
    };
  };
  await page.evaluate(() => {
    globalThis.setTimeout(() => void globalThis.fetch("/api/next/jobs"), 3_000);
  });
  await triggerJobsPoll(page, () => polls);
  assert.equal(polls, 1);
});

/** A desktop session with Gordon (a CRAM) and Helen (a VCF) by default. */
async function openDesktop(
  browser,
  {
    people = [gordon, helen],
    savedAcknowledgement,
    savedConsentVersion,
    useNamesInLinks,
    viewport = { width: 1440, height: 900 },
  } = {}
) {
  const page = await browser.newPage({ viewport });
  page.setDefaultTimeout(12_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "tasks-test";
  });
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: { version: "2301", people: typeof people === "function" ? people() : people, unassigned: [] },
    })
  );
  await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        remote: false,
        bundleGeneration: 1,
        useNamesInLinks,
        network: { consent: "deferred" },
        values: {},
        ...(savedAcknowledgement === undefined ? {} : { healthTasksAcknowledged: savedAcknowledgement }),
        ...(savedConsentVersion === undefined ? {} : { healthTasksConsentVersion: savedConsentVersion }),
      },
    })
  );
  await page.route("**/api/state/save", (route) => route.fulfill({ json: {} }));
  await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: ops.map(({ op, kind }) => ({ op, kind })) } }));
  await page.route("**/v1/ops/**", (route) => {
    const op = new URL(route.request().url()).pathname.slice("/v1/ops/".length);
    return route.fulfill({ json: ops.find((item) => item.op === op) ?? ops[0] });
  });
  await page.route("**/v1/system", (route) =>
    route.fulfill({ json: { architecture: "x86_64", gpu: "none", logical_cpus: 4, memory_bytes: null } })
  );
  await page.route("**/v1/estimate", (route) =>
    route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
  );
  return page;
}

test(
  "#2907: every task uses the shared quick-task icon in light and dark at desktop and phone widths",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await openDesktop(browser);
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      for (const theme of ["light", "dark"]) {
        await page.emulateMedia({ colorScheme: theme });
        await page.goto(`${url}/next/people/${gordonSlug}`);
        await page.locator(".person-options a").first().waitFor();
        await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
        const quickIcons = await page
          .locator(".person-options a")
          .evaluateAll((links) =>
            links.map((link) => ({ href: link.getAttribute("href"), icon: link.querySelector("svg").outerHTML }))
          );
        await page.goto(`${url}/next/tasks/${gordonSlug}`);
        await page.getByRole("heading", { level: 1, name: "Tasks for Gordon McDonald", exact: true }).waitFor();
        for (const { href, icon } of quickIcons) {
          const row = page.locator(`.task-row[href="${href}"]`);
          assert.equal(await row.locator(".task-copy svg").evaluate((svg) => svg.outerHTML), icon);
        }
        await assertMainFits(page);

        // The full list also covers tasks not offered for this person's CRAM.
        await page.goto(`${url}/next/tasks`);
        await page.locator(".task-row").first().waitFor();
        const mapping = readFileSync(new URL("../src/tasks/icons.ts", import.meta.url), "utf8");
        const mappedIds = [...mapping.matchAll(/^ {2}(?:"([^"\n]+)"|(\w+)):/gm)].map((match) => match[1] ?? match[2]);
        const results = await page.locator(".task-row").evaluateAll((rows) =>
          rows.map((row) => {
            const svg = row.querySelector(".task-copy svg");
            return {
              id: row.getAttribute("href").split("/").at(-1),
              kindsAligned:
                Math.abs(
                  row.querySelector(".task-kinds").getBoundingClientRect().x +
                    parseFloat(globalThis.getComputedStyle(row.querySelector(".task-kinds")).paddingInlineStart) -
                    row.querySelector(".task-copy strong").getBoundingClientRect().x
                ) <= 1,
              hidden: svg?.getAttribute("aria-hidden"),
              width: svg?.getBoundingClientRect().width,
              height: svg?.getBoundingClientRect().height,
              colourMatches: Boolean(
                svg && globalThis.getComputedStyle(svg).color === globalThis.getComputedStyle(row).color
              ),
            };
          })
        );
        assert.deepEqual(
          results.map(({ id }) => id).sort(),
          mappedIds.sort(),
          "every listed task has an explicit shared icon"
        );
        for (const result of results) {
          assert.equal(result.kindsAligned, true, `${result.id} metadata aligns with the title at ${width}px`);
          assert.equal(result.hidden, "true", `${result.id} icon is decorative`);
          assert.equal(result.width, 16, `${result.id} icon width`);
          assert.equal(result.height, 16, `${result.id} icon height`);
          assert.equal(result.colourMatches, true, `${result.id} inherits the row colour in ${theme}`);
        }
        await assertMainFits(page);
      }
    }
  }
);

test(
  "#2301: the Tasks page lists every task by goal, its search knows Classic names, and it fits a phone",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await openDesktop(browser);
    await page.goto(`${url}/next/tasks`);
    const main = page.getByRole("main");
    for (const group of [
      "Share with DNA-testing and genealogy sites",
      "Lineage and ancestry",
      "Health and medicines (research use)",
      "Check and tidy",
      "Make new files",
      "Specialist",
      "Advanced",
    ]) {
      await main.getByRole("heading", { level: 2, name: group, exact: true }).waitFor();
    }
    const navTasks = page.getByRole("navigation", { name: "WGS Extract" }).locator('a[href="/next/tasks"]');
    assert.equal(await navTasks.getAttribute("aria-current"), "page");
    assert.equal(await main.getByRole("link", { name: /^Generate cFASTA/ }).getAttribute("href"), "/next/task/cfasta");
    await main.getByRole("link", { name: /^Unsort, unindex or compress/ }).waitFor();
    await main.getByRole("link", { name: /^Private Y variants/ }).waitFor();

    const search = main.getByRole("searchbox", { name: "Find a task" });
    await search.fill("Analyze & Report");
    await main.getByRole("link", { name: /^Check a genome file/ }).waitFor();
    assert.equal(await main.getByRole("link", { name: /^Make microarray files/ }).count(), 0);
    await search.fill("no task has this name");
    await main.getByText("No tasks match this search.", { exact: true }).waitFor();
    await search.fill("");

    await page.setViewportSize({ width: 390, height: 844 });
    await assertMainFits(page);
  }
);

test(
  "#2301: the person page keeps its summary, shows a short list of top tasks and links to the person's Tasks page",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await openDesktop(browser);
    await page.goto(`${url}/next/people/${gordonSlug}`);
    const main = page.getByRole("main");
    await main.getByRole("heading", { level: 2, name: "Coverage", exact: true }).waitFor();
    await main.getByRole("heading", { level: 2, name: "Made from these files", exact: true }).waitFor();
    const tasks = main.getByRole("complementary").filter({ hasText: "Do with this genome" });
    const names = await tasks
      .locator(".person-options a")
      .evaluateAll((links) => links.map((link) => link.getAttribute("aria-label")));
    assert.deepEqual(names, [
      "Make microarray files",
      "Haplogroups and Ancestral Roots",
      "Upload to YFull",
      "Convert",
      "Find variants",
      "Check a genome file",
    ]);
    assert.equal(
      await tasks.getByRole("link", { name: "Convert", exact: true }).getAttribute("href"),
      `/next/task/convert/${gordonSlug}/${cramSlug}`
    );

    await tasks.getByRole("link", { name: "More tasks for Gordon McDonald", exact: true }).click();
    await page.waitForURL(new RegExp(`/next/tasks/${gordonSlug}$`));
    await main.getByRole("heading", { level: 1, name: "Tasks for Gordon McDonald", exact: true }).waitFor();
    assert.equal(
      await main.getByRole("link", { name: /^Extract part of a genome/ }).getAttribute("href"),
      `/next/task/extract/${gordonSlug}/${cramSlug}`
    );
    assert.equal(await main.getByRole("link", { name: /^Work with raw data files/ }).count(), 0);
    assert.equal(await main.getByRole("link", { name: /^Dog or cat genome/ }).count(), 0);
    await main.getByText(/^\d+ more tasks need other kinds of files\./).waitFor();
    await main.getByRole("link", { name: "Show all tasks", exact: true }).click();
    await page.waitForURL(/\/next\/tasks$/);
    await main.getByRole("link", { name: /^Dog or cat genome/ }).waitFor();
  }
);

test("#2301: a BCF-only person sees compatible tasks on both person pages", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await openDesktop(browser, { people: [morgan] });
  await page.goto(`${url}/next/people/${morganSlug}`);
  const main = page.getByRole("main");
  const shortlist = main.getByRole("complementary", { name: "" }).filter({ hasText: "More tasks for Morgan Bell" });
  const cfasta = shortlist.getByRole("link", { name: "Generate cFASTA", exact: true });
  assert.equal(await cfasta.getAttribute("href"), `/next/task/cfasta/${morganSlug}/${bcfSlug}`);
  await shortlist.getByRole("link", { name: "Annotate variants", exact: true }).waitFor();
  assert.equal(await shortlist.getByRole("link", { name: "Find variants", exact: true }).count(), 0);

  await shortlist.getByRole("link", { name: "More tasks for Morgan Bell", exact: true }).click();
  await main.getByRole("heading", { level: 1, name: "Tasks for Morgan Bell" }).waitFor();
  for (const [name, id] of [
    ["Generate cFASTA", "cfasta"],
    ["Fix a FamilyTreeDNA Big Y file", "ftdna-repair"],
    ["Unsort, unindex or compress", "indexes"],
    ["Runs of homozygosity", "roh"],
  ]) {
    const link = main.getByRole("link", { name: new RegExp(`^${name}`) });
    assert.equal(await link.getAttribute("href"), `/next/task/${id}/${morganSlug}/${bcfSlug}`);
  }
  assert.equal(await main.getByRole("link", { name: /^Extract part of a genome/ }).count(), 0);
  assert.equal(await main.getByRole("link", { name: /^What changed since my last report/ }).count(), 0);
});

test(
  "#2301: person Tasks list what matches a file needing an index without selecting it",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const unindexed = {
      ...gordon,
      files: [{ ...gordon.files[0], status: "needs_fix", readiness: { coordinate_sorted: true, index: "missing" } }],
    };
    const page = await openDesktop(browser, { people: [unindexed] });
    await page.goto(`${url}/next/people/${gordonSlug}`);
    const main = page.getByRole("main");
    await main.getByRole("link", { name: "More tasks for Gordon McDonald", exact: true }).click();
    await main.getByRole("heading", { level: 1, name: "Tasks for Gordon McDonald" }).waitFor();
    const check = main.getByRole("link", { name: /^Check a genome file/ });
    assert.equal(await check.getAttribute("href"), `/next/task/check/${gordonSlug}`);
    assert.equal(await main.getByText("No tasks match this search.", { exact: true }).count(), 0);
  }
);

test(
  "#2301: task pages keep guided options collapsed and explicit operation links open the full form",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await openDesktop(browser);
    const main = page.getByRole("main");

    // Guided settings wait under All options, but the conversion action does not.
    await page.goto(`${url}/next/task/convert/${gordonSlug}/${cramSlug}`);
    await main.getByRole("heading", { level: 1, name: /^Convert/ }).waitFor();
    assert.equal(
      await main.getByRole("link", { name: "Back to Tasks" }).getAttribute("href"),
      `/next/tasks/${gordonSlug}`
    );
    const options = main.locator("details.task-options");
    assert.equal(await options.evaluate((details) => details.open), false);
    assert.equal(await main.getByRole("region", { name: "Tool actions" }).count(), 0);
    await options.getByText("All options", { exact: true }).click();
    await main.getByRole("region", { name: "Conversion action" }).waitFor();
    assert.equal(await main.getByRole("region", { name: "Tool actions" }).count(), 0);
    const reference = options.getByRole("textbox", { name: /^Reference/ });
    await reference.fill("/fixture/reference.fa");
    const summary = options.getByText("All options", { exact: true });
    await summary.click();
    await reference.waitFor({ state: "hidden" });
    await summary.click();
    await reference.waitFor();
    assert.equal(await reference.inputValue(), "/fixture/reference.fa");

    // A link that names the tool opens All options on its own, one click from the guided page.
    await page.goto(`${url}/next/task/convert/${gordonSlug}/${cramSlug}?tool=convert-format&op=reads%2Fconvert`);
    await main.getByRole("region", { name: "Tool actions" }).waitFor();
    assert.equal(await options.evaluate((details) => details.open), true);
    await main.getByRole("link", { name: "Show fewer options", exact: true }).click();
    await page.waitForURL(new RegExp(`/next/task/convert/${gordonSlug}/${cramSlug}$`));
    await main.getByRole("heading", { level: 1, name: "Convert Gordon McDonald’s CRAM" }).waitFor();
    assert.equal(await options.evaluate((details) => details.open), false);

    // A tool task shows its forms, one per part, with the file chosen.
    await page.goto(`${url}/next/task/check/${gordonSlug}/${cramSlug}`);
    await main.getByRole("heading", { level: 1, name: "Check a genome file", exact: true }).waitFor();
    const parts = main.getByRole("navigation", { name: "Choose what to do" });
    await parts.getByRole("link", { name: "Detailed Coverage", exact: true }).click();
    await page.waitForURL(new RegExp(`/next/task/check/${gordonSlug}/${cramSlug}\\?tool=coverage$`));
    assert.equal(
      await parts.getByRole("link", { name: "Detailed Coverage", exact: true }).getAttribute("aria-current"),
      "page"
    );
    await main.getByRole("region", { name: "Source" }).getByText(gordon.files[0].name, { exact: true }).waitFor();

    await page.goto(`${url}/next/task/not-a-task`);
    await main.getByRole("heading", { level: 1, name: "Task not found", exact: true }).waitFor();
  }
);

test("#2301: guided actions and expanded All options fit the task viewport", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-guided", "--mock-tool-jobs"]);
  const browser = await launchBrowser(t);

  await Promise.all(
    [
      { width: 1440, height: 900 },
      { width: 390, height: 844 },
    ].map(async (viewport) => {
      const page = await browser.newPage({ viewport });
      try {
        const main = page.getByRole("main");
        const options = main.locator("details.task-options");
        for (const task of ["convert", "microarray", "haplogroups"]) {
          await page.goto(`${url}/next/task/${task}`);
          const source = main.getByRole("textbox", { name: task === "convert" ? "From" : "Made from", exact: true });
          await source.fill("/fixture/example.bam");
          const action = main.getByRole("button", {
            name: task === "convert" ? "Convert" : task === "microarray" ? "Make the files" : "Find Y-DNA haplogroup",
            exact: true,
          });
          const collapsed = await action.elementHandle();
          assert.ok(collapsed);
          await options.getByText("All options", { exact: true }).click();
          await options
            .getByRole("textbox", { name: /^Reference/ })
            .first()
            .waitFor();
          assert.equal(await source.count(), 1);
          assert.equal(await options.getByRole("textbox", { name: /^Input file/ }).count(), 0);
          assert.equal(await main.getByRole("region", { name: "Tool actions" }).count(), 0);
          assert.equal(await action.evaluate((expanded, original) => expanded === original, collapsed), true);
          if (task !== "haplogroups") {
            const [content, bar] = await settledBoundingBoxes(page, [main, main.locator(".sticky-actions")]);
            assert.equal(bar.x, content.x, `${task} footer starts at the edge of the scrolling page`);
            assert.equal(bar.width, content.width, `${task} footer spans the scrolling page`);
            assert.ok(
              Math.abs(bar.y + bar.height - viewport.height) < 1,
              `${task} footer sticks to the viewport bottom`
            );
          }
          await assertMainFits(page);
        }
      } finally {
        await page.close();
      }
    })
  );
});

test(
  "#2301: one source and advanced settings feed guided preflight and submission even after closing All options",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided", "--mock-tool-jobs"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    const main = page.getByRole("main");
    const input = "/fixture/example.bam";
    await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));

    for (const { task, op, label, field, role, value, expected, key, action } of [
      {
        task: "convert",
        op: "reads/convert",
        label: "From",
        field: "Region",
        role: "textbox",
        value: "chr1:100-200",
        expected: "chr1:100-200",
        key: "region",
        action: "Convert",
      },
      {
        task: "microarray",
        op: "microarray/make",
        label: "Made from",
        field: "CPU threads",
        role: "spinbutton",
        value: "3",
        expected: 3,
        key: "threads",
        action: "Make the files",
      },
      {
        task: "haplogroups",
        op: "lineage/y",
        label: "Made from",
        field: "Minimum base agreement (%)",
        role: "spinbutton",
        value: "88",
        expected: 88,
        key: "base_majority",
        action: "Find Y-DNA haplogroup",
      },
    ]) {
      await page.goto(`${url}/next/task/${task}`);
      await main.getByRole("textbox", { name: label, exact: true }).fill(input);
      const options = main.getByText("All options", { exact: true });
      await options.click();
      const fieldControl = main.getByRole(role, { name: field, exact: true });
      const check = page.waitForRequest((request) => {
        if (!request.url().endsWith("/v1/estimate")) return false;
        const body = request.postDataJSON();
        return body.op === op && body.params[key] === expected;
      });
      await fieldControl.fill(value);
      await options.click();
      await fieldControl.waitFor({ state: "hidden" });
      const estimate = (await check).postDataJSON().params;
      assert.equal(estimate.input, input);
      assert.equal(estimate.network, "off");
      const started = page.waitForRequest(
        (request) => request.method() === "POST" && request.url().endsWith(`/v1/ops/${op}`)
      );
      await main.getByRole("button", { name: action, exact: true }).click();
      const params = (await started).postDataJSON();
      assert.equal(params.input, input);
      assert.equal(params[key], expected);
    }
  }
);

test("#2301: a microarray link uses its file instead of another eligible source", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const twoFiles = { ...gordon, files: [gordon.files[0], helen.files[0]] };
  const page = await openDesktop(browser, { people: [twoFiles] });
  const taskUrl = `/next/task/microarray/${gordonSlug}`;
  const source = page.getByRole("region", { name: "Source file" });
  await page.goto(`${url}${taskUrl}/${cramSlug}`);
  await source.getByText(gordon.files[0].name, { exact: true }).waitFor();
  await page.evaluate(
    (target) => {
      const view = document.defaultView;
      view.history.pushState(null, "", target);
      view.dispatchEvent(new view.PopStateEvent("popstate"));
    },
    `${taskUrl}/${slugFor("file-vcf")}`
  );
  await source.getByText(helen.files[0].name, { exact: true }).waitFor();
});

test(
  "#2470: changing a linked microarray source keeps the draft and survives reload",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const vcf = helen.files[0];
    const page = await openDesktop(browser, {
      people: [{ ...gordon, files: [gordon.files[0], vcf] }],
      useNamesInLinks: true,
    });
    const taskUrl = `${url}/next/task/microarray/${gordonSlug}`;
    const source = page.getByRole("region", { name: "Source file" });
    await page.goto(`${taskUrl}/${cramSlug}`);
    await source.getByText("gordon.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    const format = page.getByRole("checkbox", { name: "CombinedKit v3", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    await page.getByRole("button", { name: "Select none", exact: true }).click();
    await format.check();
    await page.getByText("All options", { exact: true }).click();
    const depth = page.getByRole("spinbutton", { name: "Minimum depth", exact: true });
    await depth.fill("12");
    await source.getByRole("button", { name: "Change person or file…" }).click();
    await page
      .getByRole("dialog", { name: "Choose a person and file" })
      .getByRole("button", { name: new RegExp(vcf.name.replaceAll(".", "\\.")) })
      .click();
    await page.waitForURL(`${taskUrl}/helen-vcf-gz-${slugFor(vcf.id)}`);
    await source.getByText(vcf.name, { exact: true }).waitFor();
    assert.equal(await format.isChecked(), true);
    assert.equal(await depth.inputValue(), "12");
    await page.reload();
    await source.getByText(vcf.name, { exact: true }).waitFor();
  }
);

test("#2470: a FASTQ-pair-only person opens Align without a file selected", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const files = [1, 2].map((mate) => ({
    id: `read-${mate}`,
    name: `gordon_R${mate}.fastq.gz`,
    location: `/fixture/gordon_R${mate}.fastq.gz`,
    kind: "FASTQ",
    size_bytes: 4096,
    status: "ready",
  }));
  const page = await openDesktop(browser, { people: [{ ...gordon, files }], useNamesInLinks: true });
  await page.goto(`${url}/next/people/${gordonSlug}`);
  const task = page.getByRole("link", { name: "Align to a reference", exact: true });
  await task.click();
  await page.waitForURL(`${url}/next/task/align/${gordonSlug}`);
  const parts = page.getByRole("navigation", { name: "Choose what to do" });
  const align = parts.getByRole("link", { name: "Align FASTQ", exact: true });
  const source = page.getByRole("region", { name: "Source", exact: true });
  const libraryFile = source.getByRole("combobox", { name: "Library file", exact: true });
  await libraryFile.waitFor();
  assert.equal(await align.getAttribute("aria-current"), "page");
  assert.equal(await libraryFile.inputValue(), "");
  for (const file of files) {
    assert.equal(await libraryFile.getByRole("option", { name: `${gordon.name} · ${file.name} (FASTQ)` }).count(), 1);
  }

  const realign = parts.getByRole("link", { name: "Realign", exact: true });
  await realign.click();
  await page.waitForURL(`${url}/next/task/align/${gordonSlug}?tool=realign`);
  assert.equal(await realign.getAttribute("aria-current"), "page");
});

test(
  "#2470: file-scoped paralog and targeted CNV operations select BAM and CRAM sources",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const cram = gordon.files[0];
    const bam = { ...cram, id: "file-bam", kind: "BAM", name: "gordon.bam", location: "/fixture/gordon.bam" };
    const page = await openDesktop(browser, { people: [{ ...gordon, files: [bam, cram] }] });
    const source = page.getByRole("region", { name: "Source", exact: true });
    for (const op of ["health/paralogs", "health/target-cnv"]) {
      for (const file of [bam, cram]) {
        await page.goto(`${url}/next/task/gene-typing/${gordonSlug}/${slugFor(file.id)}?op=${encodeURIComponent(op)}`);
        await source.getByText(file.name, { exact: true }).waitFor();
        await source.getByRole("button", { name: "Change", exact: true }).click();
        assert.equal(await source.getByRole("combobox", { name: "Library file", exact: true }).inputValue(), file.id);
      }
    }
  }
);

test(
  "#2301: a file chooses a part by declared inputs but does not override explicit parts",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const bam = {
      ...gordon.files[0],
      id: "file-bam",
      kind: "BAM",
      name: "gordon.bam",
      location: "/fixture/gordon.bam",
    };
    const page = await openDesktop(browser, { people: [{ ...gordon, files: [bam] }, helen] });
    const parts = page.getByRole("navigation", { name: "Choose what to do" });
    const current = parts.locator('[aria-current="page"]');
    const vcfSlug = slugFor("file-vcf");
    await page.goto(`${url}/next/task/combine-split/${helenSlug}/${vcfSlug}`);
    await current.and(parts.getByRole("link", { name: "Merge variant calls", exact: true })).waitFor();
    await page.getByRole("main").getByText(helen.files[0].name, { exact: true }).waitFor();

    await page.goto(`${url}/next/task/long-reads/${gordonSlug}/${slugFor(bam.id)}`);
    await current.and(parts.getByRole("link", { name: "Methylation", exact: true })).waitFor();
    const basecall = parts.getByRole("link", { name: "Basecall Nanopore signal", exact: true });
    await basecall.click();
    await page.waitForURL(/\?tool=basecall$/);
    await current.and(basecall).waitFor();
  }
);

test("#2301: task operations default to the linked file's primary input", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const vcf = { ...helen.files[0], name: "helen.vcf", location: "/fixture/helen.vcf" };
  const page = await openDesktop(browser, { people: [{ ...helen, files: [vcf] }, morgan] });
  const main = page.getByRole("main");
  const linkedVcf = `${helenSlug}/${slugFor(vcf.id)}`;
  const source = main.getByRole("region", { name: "Source", exact: true });
  const selected = (op) => main.locator(`input[type=radio][value="${op}"]:checked`);

  await page.goto(`${url}/next/task/indexes/${linkedVcf}`);
  await selected("vcf/compress").waitFor();
  await source.getByText(vcf.name, { exact: true }).waitFor();

  await page.goto(`${url}/next/task/ftdna-repair/${linkedVcf}`);
  await selected("vcf/repair").waitFor();
  await source.getByText(vcf.name, { exact: true }).waitFor();

  await page.goto(`${url}/next/task/check/${linkedVcf}?tool=sort-index`);
  await selected("vcf/sort").waitFor();
  await source.getByText(vcf.name, { exact: true }).waitFor();

  await page.goto(`${url}/next/task/indexes/${morganSlug}/${bcfSlug}`);
  await main.locator('[aria-current="page"][href$="?tool=unindex-vcf"]').waitFor();
  await source.getByText(morgan.files[0].name, { exact: true }).waitFor();

  await page.goto(`${url}/next/task/indexes/${linkedVcf}?op=reads%2Funsort`);
  await selected("reads/unsort").waitFor();
  assert.equal(await source.getByText(vcf.name, { exact: true }).count(), 0);
});

for (const [choice, query] of [
  ["inferred", ""],
  ["explicit", "?tool=sort-index"],
]) {
  test(`#2301: Library refresh preserves the form with an ${choice} tool`, { timeout: 60_000 }, async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await openDesktop(browser, { useNamesInLinks: false });
    await page.clock.install();
    const jobs = [];
    let jobsPolls = 0;
    const updatedName = "Helen Updated";
    await page.route("**/api/next/jobs*", (route) => {
      jobsPolls += 1;
      return route.fulfill({ json: { jobs } });
    });
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({
        json: { people: [{ ...helen, name: jobs.length ? updatedName : helen.name }], unassigned: [] },
      })
    );
    await page.goto(`${url}/next/task/indexes/${slugFor(helen.id)}/${slugFor(helen.files[0].id)}${query}`);
    const main = page.getByRole("main");
    await main.locator('input[type=radio][value="vcf/compress"]:checked').waitFor();
    const source = main.getByRole("region", { name: "Source", exact: true });
    await source.getByText(helen.name, { exact: true }).waitFor();
    const output = main.getByRole("textbox", { name: "Save as", exact: true });
    const draft = "/fixture/custom-output.vcf.gz";
    await output.fill(draft);
    const original = await output.elementHandle();

    // A completed background job triggers a Library reload. Only the person's display name changes.
    const finished = new Date().toISOString();
    jobs.push({ id: "background-job", op: "reads/index", status: "succeeded", created: finished, finished });
    await triggerJobsPoll(page, () => jobsPolls);
    await source.getByText(updatedName, { exact: true }).waitFor();
    assert.equal(await original.evaluate((element) => element.isConnected), true, "the form stayed mounted");
    assert.equal(await output.inputValue(), draft);
  });
}

for (const edited of [true, false]) {
  test(
    `#2470: a new Library file ${edited ? "keeps the edited" : "can change the untouched"} inferred part`,
    { timeout: 60_000 },
    async (t) => {
      const url = await startPreview(t);
      const browser = await launchBrowser(t);
      const page = await openDesktop(browser);
      await page.clock.install();
      const fastq = {
        id: "file-fastq",
        name: "gordon.fastq.gz",
        location: "/fixture/gordon.fastq.gz",
        kind: "FASTQ",
        size_bytes: 4096,
        status: "ready",
      };
      const jobs = [];
      let jobsPolls = 0;
      await page.route("**/api/next/jobs*", (route) => {
        jobsPolls += 1;
        return route.fulfill({ json: { jobs } });
      });
      await page.route("**/v1/library?include_unlisted=1", (route) =>
        route.fulfill({
          json: { people: [{ ...gordon, files: jobs.length ? [fastq, ...gordon.files] : [fastq] }], unassigned: [] },
        })
      );
      const inferenceStarted = Promise.withResolvers();
      const releaseInference = Promise.withResolvers();
      t.after(releaseInference.resolve);
      await page.route("**/v1/ops/reads/realign", async (route) => {
        if (jobs.length) {
          inferenceStarted.resolve();
          await releaseInference.promise;
        }
        await route.fallback();
      });

      await page.goto(`${url}/next/task/align/${gordonSlug}`, { waitUntil: "domcontentloaded", timeout: 30_000 });
      const parts = page.getByRole("navigation", { name: "Choose what to do" });
      const align = parts.getByRole("link", { name: "Align FASTQ", exact: true });
      const realign = parts.getByRole("link", { name: "Realign", exact: true });
      const sample = page.getByRole("textbox", { name: "Sample name", exact: true });
      await sample.waitFor();
      assert.equal(await align.getAttribute("aria-current"), "page");
      const draft = "custom-sample";
      if (edited) await sample.fill(draft);
      const original = await sample.elementHandle();

      const finished = new Date().toISOString();
      jobs.push({ id: "background-align", op: "reads/align", status: "succeeded", created: finished, finished });
      await triggerJobsPoll(page, () => jobsPolls);
      await inferenceStarted.promise;
      assert.equal(
        await original.evaluate((element) => element.isConnected),
        true,
        "the form stayed mounted during inference"
      );
      const inferred = page.waitForResponse("**/v1/ops/reads/realign");
      releaseInference.resolve();
      await (await inferred).finished();
      if (edited) {
        assert.equal(await sample.inputValue(), draft);
        assert.equal(await align.getAttribute("aria-current"), "page");
        await realign.click();
        await page.waitForURL(/\?tool=realign$/);
      }
      await realign.and(parts.locator('[aria-current="page"]')).waitFor();
    }
  );
}

test(
  "#2301/#2652: clinical health reports appear after a one-time acknowledgement while general bioinformatics tools stay visible",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t, { acknowledgeHealthTasks: false });
    const page = await openDesktop(browser);
    const main = page.getByRole("main");

    // Before acknowledgement: clinical reports are behind HealthGate, while general tools
    // (gene/rsID lookup, VCF annotation, gene typing) are visible and directly navigable.
    await page.goto(`${url}/next/tasks`);
    const health = main.getByRole("region", { name: "Health and medicines (research use)" });
    await health.getByRole("heading", { name: "Research reports, not clinical diagnosis" }).waitFor();
    assert.equal(await health.getByRole("link").count(), 0);
    await main.getByRole("link", { name: /^Look up a gene or variant/ }).waitFor();
    await main.getByRole("link", { name: /^Annotate variants/ }).waitFor();
    await main.getByRole("link", { name: /^Gene typing/ }).waitFor();

    // Person page shows Annotate variants directly without requiring HealthGate acknowledgement.
    await page.goto(`${url}/next/people/${helenSlug}`);
    await main.getByRole("link", { name: "More tasks for Helen McDonald", exact: true }).waitFor();
    await main.getByRole("link", { name: "Annotate variants", exact: true }).waitFor();
    assert.equal(await main.getByRole("link", { name: "Medicines and genes", exact: true }).count(), 0);

    // Direct navigation to unhidden bioinformatics tools works without a clinical disclaimer wall.
    for (const [taskId, taskHeading] of [
      ["gene", "Look up a gene or variant"],
      ["annotate", "Annotate variants"],
      ["gene-typing", "Gene typing"],
    ]) {
      await page.goto(`${url}/next/task/${taskId}`);
      await main.getByRole("heading", { level: 1, name: taskHeading, exact: true }).waitFor();
      assert.equal(await main.getByRole("heading", { name: "Research reports, not clinical diagnosis" }).count(), 0);
    }

    // A direct link to a clinical report asks first. An acknowledgement made before settings load is still saved.
    const settings = Promise.withResolvers();
    await page.route(
      "**/api/next/settings",
      async (route) => {
        await settings.promise;
        await route.fallback();
      },
      { times: 1 }
    );
    await page.goto(`${url}/next/task/personal-report`);
    const heading = main.getByRole("heading", { level: 1, name: "Personal report", exact: true });
    await main.getByRole("heading", { level: 2, name: "Research reports, not clinical diagnosis" }).waitFor();
    assert.equal(await main.locator("section.health-gate").getAttribute("data-consent-version"), "1");
    assert.equal(await main.getByRole("region", { name: "Tool actions" }).count(), 0);
    const saved = page.waitForRequest("**/api/state/save");
    await main.getByRole("button", { name: "Show health reports", exact: true }).click();
    await heading.and(page.locator(":focus")).waitFor();
    settings.resolve();
    await main.getByRole("region", { name: "Tool actions" }).waitFor();
    const savedState = (await saved).postDataJSON()?.state;
    assert.equal(savedState?.healthTasksAcknowledged, true);
    assert.equal(savedState?.healthTasksConsentVersion, 1);
    assert.equal(await page.evaluate(() => globalThis.localStorage.getItem("wgse-next-health-acknowledged")), "1");

    await page.goto(`${url}/next/tasks`);
    await health.getByRole("link", { name: /^Personal report/ }).waitFor();
    await health.getByRole("link", { name: /^Medicines and genes/ }).waitFor();
    await health.getByRole("link", { name: /^Polygenic scores/ }).waitFor();
    await page.goto(`${url}/next/people/${helenSlug}`);
    await main.getByRole("link", { name: "Medicines and genes", exact: true }).waitFor();

    // A new launch has a new origin and empty localStorage; the desktop's saved consent_version still applies.
    // A launch with consent_version 0 (unacknowledged) still shows the gate.
    await Promise.all([
      (async () => {
        const relaunch = await openDesktop(browser, { savedAcknowledgement: true, savedConsentVersion: 1 });
        try {
          await relaunch.goto(`${url}/next/tasks`);
          await relaunch
            .getByRole("main")
            .getByRole("region", { name: "Health and medicines (research use)" })
            .getByRole("link", { name: /^Personal report/ })
            .waitFor();
        } finally {
          await relaunch.close();
        }
      })(),
      (async () => {
        const unacknowledged = await openDesktop(browser, { savedAcknowledgement: false, savedConsentVersion: 0 });
        try {
          await unacknowledged.goto(`${url}/next/tasks`);
          await unacknowledged
            .getByRole("main")
            .getByRole("region", { name: "Health and medicines (research use)" })
            .getByRole("heading", { name: "Research reports, not clinical diagnosis" })
            .waitFor();
        } finally {
          await unacknowledged.close();
        }
      })(),
    ]);
  }
);

test(
  "#2301: Library multi-selection opens shared multi-person task pages prefilled at desktop and phone widths",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const family = [
      {
        ...gordon,
        relationship: "self",
        files: [
          ...gordon.files,
          {
            id: "file-gordon-vcf",
            name: "gordon.vcf.gz",
            location: "/fixture/gordon.vcf.gz",
            kind: "VCF",
            build: "GRCh38",
            size_bytes: 350_000_000,
            status: "ready",
          },
          {
            id: "file-gordon-cfa",
            name: "gordon.cfa.gz",
            location: "/fixture/gordon.cfa.gz",
            kind: "CFASTA",
            build: "GRCh38",
            size_bytes: 200_000_000,
            status: "ready",
          },
        ],
      },
      {
        ...helen,
        relationship: "mother of Gordon McDonald",
        files: [
          ...helen.files,
          {
            id: "file-helen-cfa",
            name: "helen.cfa.gz",
            location: "/fixture/helen.cfa.gz",
            kind: "CFASTA",
            build: "GRCh38",
            size_bytes: 200_000_000,
            status: "ready",
          },
        ],
      },
      {
        id: "person-alex",
        name: "Alex McDonald",
        relationship: "father of Gordon McDonald",
        files: [
          {
            id: "file-alex-vcf",
            name: "alex.vcf.gz",
            location: "/fixture/alex.vcf.gz",
            kind: "VCF",
            build: "GRCh38",
            size_bytes: 380_000_000,
            status: "ready",
          },
          {
            id: "file-alex-cfa",
            name: "alex.cfa.gz",
            location: "/fixture/alex.cfa.gz",
            kind: "CFASTA",
            build: "GRCh38",
            size_bytes: 200_000_000,
            status: "ready",
          },
        ],
      },
    ];
    const page = await openDesktop(browser, { people: family });
    const main = page.getByRole("main");

    // 1. Selecting 1 person hints to pick another; selecting 2 people opens the multi-person task bar.
    await page.goto(`${url}/next/`);
    const selectPerson = (name) => main.getByRole("checkbox", { name: `Select ${name}`, exact: true }); // locator-guard: dynamic — person name interpolation
    await selectPerson("Gordon McDonald").check();
    const bar = main.getByRole("region", { name: "Selected people", exact: true });
    await bar.getByText("1 person selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    await bar.getByText("Select at least one more person to compare or run a family task.", { exact: true }).waitFor();

    await selectPerson("Helen McDonald").check();
    await bar.getByText("2 people selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    await assertMainFits(page);

    // 2. Compare with a relative navigates to the shared /next/task/relatives page with both people pre-checked.
    await bar.getByRole("link", { name: "Compare with a relative", exact: true }).click();
    await page.waitForURL(/\/next\/task\/relatives\?source=/);
    await main.getByRole("heading", { level: 1, name: "Compare with a relative", exact: true }).waitFor();
    await main.getByText("2 files selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selected count
    assert.equal(await main.getByRole("checkbox", { name: "Gordon McDonald", exact: true }).isChecked(), true); // locator-guard: dynamic — fixture person name
    assert.equal(await main.getByRole("checkbox", { name: "Helen McDonald", exact: true }).isChecked(), true); // locator-guard: dynamic — fixture person name

    // 3. Selecting 3 family members and choosing Family trio prefills Child, Mother and Father by relationship.
    await page.goto(`${url}/next/`);
    await selectPerson("Helen McDonald").check();
    await selectPerson("Alex McDonald").check();
    await selectPerson("Gordon McDonald").check();
    await bar.getByText("3 people selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    await bar.getByRole("link", { name: "Family trio", exact: true }).click();
    await page.waitForURL(/\/next\/task\/trio\?source=/);
    await main.getByRole("heading", { level: 1, name: "Family trio", exact: true }).waitFor();
    await main.getByRole("combobox", { name: "Child", exact: true }).waitFor();
    assert.equal(await main.getByRole("combobox", { name: "Child", exact: true }).inputValue(), "file-gordon-vcf");
    assert.equal(await main.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "file-vcf");
    assert.equal(await main.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "file-alex-vcf");

    // 4. Selecting 2 people with cFASTA files and choosing Compare cFASTA files prefills both files on the shared task page.
    await page.goto(`${url}/next/`);
    await selectPerson("Gordon McDonald").check();
    await selectPerson("Helen McDonald").check();
    await bar.getByRole("link", { name: "Compare cFASTA files", exact: true }).click();
    await page.waitForURL(
      (next) =>
        next.pathname === "/next/task/cfasta" &&
        next.searchParams.get("tool") === "cfasta-compare" &&
        next.searchParams.getAll("source").length === 2
    );
    const compareUrl = new URL(page.url());
    assert.equal(compareUrl.pathname, "/next/task/cfasta");
    assert.equal(compareUrl.searchParams.get("tool"), "cfasta-compare");
    assert.deepEqual(compareUrl.searchParams.getAll("source"), [
      `gordon-cfa-gz-${slugFor("file-gordon-cfa")}`,
      `helen-cfa-gz-${slugFor("file-helen-cfa")}`,
    ]);
    await main.getByRole("textbox", { name: "Second cFASTA or microarray file", exact: true }).waitFor();
    assert.equal(
      await main.getByRole("textbox", { name: "Second cFASTA or microarray file", exact: true }).inputValue(),
      "/fixture/helen.cfa.gz"
    );

    // 5. Selecting 3 people with cFASTA files and choosing Trio-phase cFASTA prefills Child, Mother and Father dropdowns.
    await page.goto(`${url}/next/`);
    await selectPerson("Alex McDonald").check();
    await selectPerson("Helen McDonald").check();
    await selectPerson("Gordon McDonald").check();
    await bar.getByRole("link", { name: "Trio-phase cFASTA (.hfna)", exact: true }).click();
    await page.waitForURL(
      (next) =>
        next.pathname === "/next/task/cfasta" &&
        next.searchParams.get("tool") === "cfasta-phase" &&
        next.searchParams.getAll("source").length === 3
    );
    const phaseUrl = new URL(page.url());
    assert.equal(phaseUrl.pathname, "/next/task/cfasta");
    assert.equal(phaseUrl.searchParams.get("tool"), "cfasta-phase");
    assert.deepEqual(phaseUrl.searchParams.getAll("source"), [
      `alex-cfa-gz-${slugFor("file-alex-cfa")}`,
      `helen-cfa-gz-${slugFor("file-helen-cfa")}`,
      `gordon-cfa-gz-${slugFor("file-gordon-cfa")}`,
    ]);
    await main.getByRole("combobox", { name: "Child", exact: true }).waitFor();
    assert.equal(await main.getByRole("combobox", { name: "Child", exact: true }).inputValue(), "file-gordon-cfa");
    assert.equal(await main.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "file-helen-cfa");
    assert.equal(await main.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "file-alex-cfa");

    // 6. Phone viewport (390 px): Library multi-selection fits without horizontal overflow and clears cleanly.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${url}/next/`);
    await selectPerson("Gordon McDonald").check();
    await selectPerson("Helen McDonald").check();
    await bar.getByText("2 people selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    await assertMainFits(page);
    await bar.getByRole("button", { name: "Clear selection", exact: true }).click();
    assert.equal(await bar.count(), 0);
  }
);

test(
  "#2301: multi-person selection guards stale links, role conflicts, click order, mixed trios, missing files and filter/delete pruning",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const ada = {
      id: "person-ada",
      name: "Ada",
      files: [
        {
          id: "file-ada-vcf",
          name: "ada.vcf.gz",
          location: "/fixture/ada.vcf.gz",
          kind: "VCF",
          build: "GRCh38",
          size_bytes: 200_000_000,
          status: "ready",
        },
        {
          id: "file-ada-cfa",
          name: "ada.cfa.gz",
          location: "/fixture/ada.cfa.gz",
          kind: "CFASTA",
          build: "GRCh38",
          size_bytes: 150_000_000,
          status: "ready",
        },
      ],
    };
    const ben = {
      id: "person-ben",
      name: "Ben",
      files: [
        {
          id: "file-ben-vcf",
          name: "ben.vcf.gz",
          location: "/fixture/ben.vcf.gz",
          kind: "VCF",
          build: "GRCh38",
          size_bytes: 200_000_000,
          status: "ready",
        },
        {
          id: "file-ben-cfa",
          name: "ben.cfa.gz",
          location: "/fixture/ben.cfa.gz",
          kind: "CFASTA",
          build: "GRCh38",
          size_bytes: 150_000_000,
          status: "ready",
        },
      ],
    };
    const cam = {
      id: "person-cam",
      name: "Cam",
      files: [
        {
          id: "file-cam-vcf",
          name: "cam.vcf.gz",
          location: "/fixture/cam.vcf.gz",
          kind: "VCF",
          build: "GRCh38",
          size_bytes: 200_000_000,
          status: "ready",
        },
        {
          id: "file-cam-cfa",
          name: "cam.cfa.gz",
          location: "/fixture/cam.cfa.gz",
          kind: "CFASTA",
          build: "GRCh38",
          size_bytes: 150_000_000,
          status: "ready",
        },
      ],
    };
    const zoeBam = {
      id: "person-zoe",
      name: "Zoe",
      files: [
        {
          id: "file-zoe-bam",
          name: "zoe.bam",
          location: "/fixture/zoe.bam",
          kind: "BAM",
          build: "GRCh38",
          size_bytes: 1_000_000_000,
          status: "ready",
          readiness: { coordinate_sorted: true, index: "present" },
        },
      ],
    };
    const emptyPerson = { id: "person-empty", name: "Empty", files: [] };
    const alex = {
      id: "person-alex-c",
      name: "Alex",
      files: [
        {
          id: "file-alex-c-vcf",
          name: "alex.vcf.gz",
          location: "/fixture/alex.vcf.gz",
          kind: "VCF",
          build: "GRCh38",
          size_bytes: 200_000_000,
          status: "ready",
        },
      ],
    };
    const momOfAlex = {
      id: "person-mom-alex",
      name: "Clara",
      relationship: "mother of Alex",
      files: [
        {
          id: "file-clara-vcf",
          name: "clara.vcf.gz",
          location: "/fixture/clara.vcf.gz",
          kind: "VCF",
          build: "GRCh38",
          size_bytes: 200_000_000,
          status: "ready",
        },
      ],
    };
    const dadOfBen = {
      id: "person-dad-ben",
      name: "Dan",
      relationship: "father of Ben",
      files: [
        {
          id: "file-dan-vcf",
          name: "dan.vcf.gz",
          location: "/fixture/dan.vcf.gz",
          kind: "VCF",
          build: "GRCh38",
          size_bytes: 200_000_000,
          status: "ready",
        },
      ],
    };
    const dadOfAlex = {
      id: "person-dad-alex",
      name: "Evan",
      relationship: "father of Alex",
      files: [
        {
          id: "file-evan-vcf",
          name: "evan.vcf.gz",
          location: "/fixture/evan.vcf.gz",
          kind: "VCF",
          build: "GRCh38",
          size_bytes: 200_000_000,
          status: "ready",
        },
      ],
    };
    const sam = {
      id: "person-sam",
      name: "Sam",
      files: [
        {
          id: "file-sam-vcf",
          name: "sam.vcf.gz",
          location: "/fixture/sam.vcf.gz",
          kind: "VCF",
          build: "GRCh38",
          size_bytes: 200_000_000,
          status: "ready",
        },
      ],
    };
    const mayaSelf = {
      id: "person-maya-self",
      name: "Maya",
      relationship: "self",
      files: [
        {
          id: "file-maya-cfa",
          name: "maya.cfa.gz",
          location: "/fixture/maya.cfa.gz",
          kind: "CFASTA",
          build: "GRCh38",
          size_bytes: 150_000_000,
          status: "ready",
        },
      ],
    };

    const allPeople = [ada, ben, cam, zoeBam, emptyPerson, alex, momOfAlex, dadOfBen, dadOfAlex, sam, mayaSelf];
    let currentPeople = [...allPeople];
    const page = await openDesktop(browser, { people: () => currentPeople });
    let createdCount = 0;
    await page.route("**/v1/library/people", (route) => {
      createdCount += 1;
      return route.fulfill({ json: { person_id: `person-created-${createdCount}`, version: `2301-${createdCount}` } });
    });

    const main = page.getByRole("main");
    const selectPerson = (name) => main.getByRole("checkbox", { name: `Select ${name}`, exact: true }); // locator-guard: dynamic — person name interpolation
    const bar = main.getByRole("region", { name: "Selected people", exact: true });

    // 1. Stale child link on consensus/phase and vcf/trio leaves all unlabeled roles blank (no mother->child promotion) and shows notice.
    const benCfaSlug = `ben-cfa-gz-${slugFor("file-ben-cfa")}`;
    const camCfaSlug = `cam-cfa-gz-${slugFor("file-cam-cfa")}`;
    await page.goto(
      `${url}/next/task/cfasta?tool=cfasta-phase&source=missing-child-000001&source=${benCfaSlug}&source=${camCfaSlug}`
    );
    await main.getByRole("combobox", { name: "Child", exact: true }).waitFor();
    assert.equal(await main.getByRole("combobox", { name: "Child", exact: true }).inputValue(), "");
    assert.equal(await main.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "");
    assert.equal(await main.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "");
    await main
      .getByText("A linked file is not available for this operation. Review the selection.", { exact: true })
      .waitFor();

    const benVcfSlug = `ben-vcf-gz-${slugFor("file-ben-vcf")}`;
    const camVcfSlug = `cam-vcf-gz-${slugFor("file-cam-vcf")}`;
    await page.goto(`${url}/next/task/trio?source=missing-child-000001&source=${benVcfSlug}&source=${camVcfSlug}`);
    await main.getByRole("combobox", { name: "Child", exact: true }).waitFor();
    assert.equal(await main.getByRole("combobox", { name: "Child", exact: true }).inputValue(), "");
    assert.equal(await main.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "");
    assert.equal(await main.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "");
    await main
      .getByText("A linked file is not available for this operation. Review the selection.", { exact: true })
      .waitFor();

    // Opening the exact same link (unlabeled mother, self child, unlabeled father) before and after removing the child:
    // before: self resolves Maya -> Child, Ada -> Mother, Cam -> Father; after: removing Maya leaves all roles blank.
    await page.goto(`${url}/next/`);
    await selectPerson("Ada").check();
    await selectPerson("Maya").check();
    await selectPerson("Cam").check();
    await bar.getByRole("link", { name: "Trio-phase cFASTA (.hfna)", exact: true }).click();
    await page.waitForURL((next) => next.pathname === "/next/task/cfasta");
    const samePhaseUrl = page.url();
    await main.getByRole("combobox", { name: "Child", exact: true }).waitFor();
    assert.equal(await main.getByRole("combobox", { name: "Child", exact: true }).inputValue(), "file-maya-cfa");
    assert.equal(await main.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "file-ada-cfa");
    assert.equal(await main.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "file-cam-cfa");

    currentPeople = allPeople.filter((person) => person.id !== mayaSelf.id);
    await page.goto(samePhaseUrl);
    await main.getByRole("combobox", { name: "Child", exact: true }).waitFor();
    assert.equal(await main.getByRole("combobox", { name: "Child", exact: true }).inputValue(), "");
    assert.equal(await main.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "");
    assert.equal(await main.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "");
    await main
      .getByText("A linked file is not available for this operation. Review the selection.", { exact: true })
      .waitFor();
    currentPeople = [...allPeople];

    // 2. Conflicting explicit relationships:
    // 2a. Different targets: Alex + "mother of Alex" + "father of Ben" leaves Father empty and shows notice.
    await page.goto(`${url}/next/`);
    await selectPerson("Alex").check();
    await selectPerson("Clara").check();
    await selectPerson("Dan").check();
    await bar.getByRole("link", { name: "Family trio", exact: true }).click();
    await page.waitForURL((next) => next.pathname === "/next/task/trio");
    await main.getByRole("combobox", { name: "Child", exact: true }).waitFor();
    assert.equal(await main.getByRole("combobox", { name: "Child", exact: true }).inputValue(), "file-alex-c-vcf");
    assert.equal(await main.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "file-clara-vcf");
    assert.equal(await main.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "");
    await main
      .getByText("Some linked family roles could not be matched automatically. Review the selection.", { exact: true })
      .waitFor();

    // 2b. Same target with non-matching child candidate: Sam + "mother of Alex" + "father of Alex" leaves all roles empty.
    await page.goto(`${url}/next/`);
    await selectPerson("Sam").check();
    await selectPerson("Clara").check();
    await selectPerson("Evan").check();
    await bar.getByRole("link", { name: "Family trio", exact: true }).click();
    await page.waitForURL((next) => next.pathname === "/next/task/trio");
    await main.getByRole("combobox", { name: "Child", exact: true }).waitFor();
    assert.equal(await main.getByRole("combobox", { name: "Child", exact: true }).inputValue(), "");
    assert.equal(await main.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "");
    assert.equal(await main.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "");
    await main
      .getByText("Some linked family roles could not be matched automatically. Review the selection.", { exact: true })
      .waitFor();

    // 3. Unlabeled checkbox click order (Cam -> Ada -> Ben) is preserved in the link and trio prefill.
    await page.goto(`${url}/next/`);
    await selectPerson("Cam").check();
    await selectPerson("Ada").check();
    await selectPerson("Ben").check();
    await bar.getByRole("link", { name: "Family trio", exact: true }).click();
    await page.waitForURL((next) => next.pathname === "/next/task/trio");
    assert.deepEqual(new URL(page.url()).searchParams.getAll("source"), [
      `cam-vcf-gz-${slugFor("file-cam-vcf")}`,
      `ada-vcf-gz-${slugFor("file-ada-vcf")}`,
      `ben-vcf-gz-${slugFor("file-ben-vcf")}`,
    ]);
    await main.getByRole("combobox", { name: "Child", exact: true }).waitFor();
    assert.equal(await main.getByRole("combobox", { name: "Child", exact: true }).inputValue(), "file-cam-vcf");
    assert.equal(await main.getByRole("combobox", { name: "Mother", exact: true }).inputValue(), "file-ada-vcf");
    assert.equal(await main.getByRole("combobox", { name: "Father", exact: true }).inputValue(), "file-ben-vcf");

    // 4. Mixed BAM + 2 VCFs never offers Family trio; unchecking the BAM restores 2-person same-class Family trio.
    await page.goto(`${url}/next/`);
    await selectPerson("Zoe").check();
    await selectPerson("Ada").check();
    await selectPerson("Ben").check();
    await bar.getByText("3 people selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    await bar.getByRole("link", { name: "Compare with a relative", exact: true }).waitFor();
    assert.equal(await bar.getByRole("link", { name: "Family trio", exact: true }).count(), 0);
    await selectPerson("Zoe").uncheck();
    await bar.getByText("2 people selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    await bar.getByRole("link", { name: "Family trio", exact: true }).waitFor();

    // 5. 3rd person with no compatible files prevents 2-source links from being offered silently.
    await selectPerson("Empty").check();
    await bar.getByText("3 people selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    await bar.getByText("No multi-person tasks fit these files.", { exact: true }).waitFor();
    assert.equal(await bar.getByRole("link").count(), 0);
    await bar.getByRole("button", { name: "Clear selection", exact: true }).click();

    // 6. Filtering prunes hidden selections and updates action links; clearing search does not reselect pruned rows.
    await selectPerson("Ada").check();
    await selectPerson("Ben").check();
    await selectPerson("Cam").check();
    const relateLink = bar.getByRole("link", { name: "Compare with a relative", exact: true });
    await relateLink.waitFor();
    assert.equal(new URL(await relateLink.getAttribute("href"), url).searchParams.getAll("source").length, 3);

    const searchBox = main.getByRole("searchbox", { name: "Filter people or files", exact: true });
    await searchBox.fill("Ada");
    await bar.getByText("1 person selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    assert.equal(await bar.getByRole("link").count(), 0);
    await searchBox.fill("NoSuchPerson");
    assert.equal(await bar.count(), 0);
    await searchBox.fill("");
    assert.equal(await selectPerson("Ada").isChecked(), false);
    assert.equal(await selectPerson("Ben").isChecked(), false);
    assert.equal(await selectPerson("Cam").isChecked(), false);

    // 7. Removing a person during Library refresh purges their selection ID so restoring that ID does not reselect them.
    await selectPerson("Ada").check();
    await selectPerson("Ben").check();
    await bar.getByText("2 people selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    await relateLink.waitFor();

    // Remove Ben from the server snapshot and trigger an in-place Library refresh while GenomeTable stays mounted.
    const dana = { id: "person-created-1", name: "Dana", files: [] };
    currentPeople = [ada, cam, zoeBam, emptyPerson, alex, momOfAlex, dadOfBen, dana];
    await main.getByRole("button", { name: "New person", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Add a person", exact: true });
    await dialog.getByRole("textbox", { name: "Name", exact: true }).fill("Dana");
    await dialog.getByRole("button", { name: "Create person", exact: true }).click();
    await bar.getByText("1 person selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
    assert.equal(await bar.getByRole("link").count(), 0);

    // Restore Ben with the same ID on the next Library refresh: Ben must remain unchecked.
    const eli = { id: "person-created-2", name: "Eli", files: [] };
    currentPeople = [ada, ben, cam, zoeBam, emptyPerson, alex, momOfAlex, dadOfBen, dana, eli];
    await main.getByRole("button", { name: "New person", exact: true }).click();
    await dialog.getByRole("textbox", { name: "Name", exact: true }).fill("Eli");
    await dialog.getByRole("button", { name: "Create person", exact: true }).click();
    await selectPerson("Ben").waitFor();
    assert.equal(await selectPerson("Ben").isChecked(), false);
    assert.equal(await selectPerson("Ada").isChecked(), true);
    await bar.getByText("1 person selected", { exact: true }).waitFor(); // locator-guard: dynamic — interpolated selection count
  }
);

test(
  "#2684: wide desktop layouts widen Library, Person, and Tasks with multi-column cards and person settings menu",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await openDesktop(browser, { viewport: { width: 1920, height: 1080 } });
    const main = page.getByRole("main");

    // 1. Library widens beyond the old 1080px cap on 1920px displays.
    await page.goto(`${url}/next/`);
    await main.getByRole("heading", { level: 1, name: "Library", exact: true }).waitFor();
    const libraryWidth = await page.locator(".page").evaluate((el) => el.getBoundingClientRect().width);
    assert.ok(libraryWidth > 1200, `Expected Library .page width > 1200px at 1920px viewport, got ${libraryWidth}`);

    // 2. #2907 ann-96413a8f: photo actions live in the top-right menu, clear of the avatar.
    await page.goto(`${url}/next/people/${gordonSlug}`);
    await main.getByRole("heading", { level: 1, name: "Gordon McDonald", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    const personWidth = await page.locator(".page").evaluate((el) => el.getBoundingClientRect().width);
    assert.ok(personWidth > 1200, `Expected Person .page width > 1200px at 1920px viewport, got ${personWidth}`);
    const personMenu = main
      .locator("header.person-heading")
      .getByRole("button", { name: "Person settings", exact: true });
    await personMenu.waitFor();
    assert.equal(await personMenu.count(), 1, "One settings menu per person heading");
    assert.equal(await personMenu.getAttribute("aria-expanded"), "false");
    assert.equal(await main.getByRole("menuitem", { name: "Choose photo…", exact: true }).count(), 0);
    await personMenu.click();
    await main.getByRole("menuitem", { name: "Choose photo…", exact: true }).waitFor();
    await page.waitForFunction(
      () => document.querySelector(".person-heading .action-menu > summary")?.getAttribute("aria-expanded") === "true"
    );
    assert.equal(await personMenu.getAttribute("aria-expanded"), "true");
    await page.keyboard.press("Escape");
    await page.waitForFunction(
      () => document.querySelector(".person-heading .action-menu > summary")?.getAttribute("aria-expanded") === "false"
    );
    assert.equal(await personMenu.getAttribute("aria-expanded"), "false");
    const avatarBox = await main.locator(".person-heading .avatar").boundingBox();
    const menuBox = await personMenu.boundingBox();
    const headingBox = await main
      .getByRole("heading", { level: 1, name: "Gordon McDonald", exact: true }) // locator-guard: dynamic — fixture person name
      .boundingBox();
    assert.ok(avatarBox && menuBox && headingBox);
    assert.ok(avatarBox.x + avatarBox.width <= headingBox.x);
    assert.ok(
      menuBox.x >= headingBox.x + headingBox.width,
      "Person settings should follow the name, not cover the avatar"
    );

    // 3. Tasks widens and renders a 2-column card grid on wide screens.
    await page.goto(`${url}/next/tasks`);
    await main.getByRole("heading", { level: 1, name: "Tasks", exact: true }).waitFor();
    const tasksWidth = await page.locator(".page").evaluate((el) => el.getBoundingClientRect().width);
    assert.ok(tasksWidth > 1200, `Expected Tasks .page width > 1200px at 1920px viewport, got ${tasksWidth}`);
    const firstListCards = main.locator(".task-list").first().locator("a.task-row");
    const card0 = await firstListCards.nth(0).boundingBox();
    const card1 = await firstListCards.nth(1).boundingBox();
    assert.ok(card0 && card1);
    assert.ok(
      Math.abs(card0.y - card1.y) < 4 && card1.x > card0.x + card0.width * 0.5,
      `Expected multi-column Tasks card grid at 1920px, got card0=${JSON.stringify(card0)} card1=${JSON.stringify(card1)}`
    );

    // 4. All three pages keep zero horizontal overflow at 390px mobile width.
    await page.setViewportSize({ width: 390, height: 844 });
    for (const path of ["/next/", `/next/people/${gordonSlug}`, "/next/tasks"]) {
      await page.goto(`${url}${path}`);
      await settledBoundingBoxes(page, [main]);
      await assertMainFits(page);
    }
  }
);

test(
  "#2301 slice 5: formerly uncurated tasks show curated options, collapsed All options, mode rules, and humanised notices",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await openDesktop(browser);
    const main = page.getByRole("main");

    // 1. Variant lookup has curated copy, Library VCF source, collapsed All options, and query validation.
    await page.goto(`${url}/next/task/gene/${helenSlug}?tool=lookup`);
    await main.getByRole("button", { name: "Look up variant", exact: true }).waitFor();
    await main.getByText("helen.vcf.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture genome filename
    const lookupOptions = main.locator("details.tool-disclosure", { hasText: "All options" });
    assert.equal(await lookupOptions.getAttribute("open"), null, "All options should start collapsed on lookup");
    await main.getByRole("textbox", { name: "dbSNP rsID" }).waitFor();
    await lookupOptions.locator("summary").click();
    await main.getByRole("spinbutton", { name: "Results per page" }).waitFor();
    await main.getByRole("button", { name: "Check inputs", exact: true }).click();
    await main.getByText("Enter an rsID, gene symbol or genomic locus.").first().waitFor();

    // 2. VCF compare uses singular Chromosome scope, keeps Reference evidence in Concordance mode,
    //    toggles mode-specific fields, and keeps specialist fields in collapsed All options.
    await page.goto(`${url}/next/task/check?tool=vcf-compare`);
    await main.getByRole("button", { name: "Compare variant files", exact: true }).waitFor();
    await main.getByRole("radio", { name: "Chromosome", exact: true }).waitFor();
    assert.equal(await main.getByRole("radio", { name: "Chromosomes", exact: true }).count(), 0);
    assert.equal(await main.getByRole("textbox", { name: "Required carriers" }).count(), 0);
    const compareOptions = main.locator("details.tool-disclosure", { hasText: "All options" });
    assert.equal(await compareOptions.getAttribute("open"), null);
    await compareOptions.locator("summary").click();
    await main.getByRole("combobox", { name: "Reference evidence" }).waitFor();
    await main.getByRole("combobox", { name: "Split complex alleles" }).waitFor();
    await main.getByRole("radio", { name: "Shared variants", exact: true }).press("Space");
    await main.getByRole("textbox", { name: "Required carriers" }).waitFor();

    // 3. Methylation by region starts with collapsed All options (always-available fields),
    //    toggles promoter/haplotype-dependent fields, and lets Browse enter a bedMethyl filename.
    await page.route("**/v1/browse**", (route) => {
      const requestUrl = new URL(route.request().url());
      if (!requestUrl.searchParams.get("root")) {
        return route.fulfill({
          json: {
            entries: [{ root: "fixture", path: "", name: "fixture", kind: "directory", absolute: "/fixture" }],
          },
        });
      }
      return route.fulfill({
        json: {
          folder: "/fixture",
          entries: [
            {
              root: "fixture",
              path: "gordon.cram",
              name: "gordon.cram",
              kind: "CRAM",
              absolute: "/fixture/gordon.cram",
            },
          ],
        },
      });
    });
    await page.goto(`${url}/next/task/long-reads/${gordonSlug}?tool=methylation-regions`);
    await main.getByRole("button", { name: "Summarise regional methylation", exact: true }).waitFor();
    const methOptions = main.locator("details.tool-disclosure", { hasText: "All options" });
    await methOptions.waitFor();
    assert.equal(
      await methOptions.getAttribute("open"),
      null,
      "All options should start collapsed on methylation/regions"
    );
    await methOptions.locator("summary").click();
    await main.getByRole("spinbutton", { name: "Minimum CpGs per region" }).waitFor();
    assert.equal(await main.getByRole("spinbutton", { name: "Promoter upstream length" }).count(), 0);
    assert.equal(await main.getByRole("spinbutton", { name: "Promoter downstream length" }).count(), 0);
    assert.equal(await main.getByRole("textbox", { name: "Phase blocks table" }).count(), 0);
    await main.getByRole("radio", { name: "Promoters", exact: true }).press("Space");
    await main.getByRole("spinbutton", { name: "Promoter upstream length" }).waitFor();
    await main.getByRole("spinbutton", { name: "Promoter downstream length" }).waitFor();
    await main.getByRole("checkbox", { name: "Split by haplotype tag" }).check();
    await main.getByRole("textbox", { name: "Phase blocks table" }).waitFor();

    // Browse dialog for methylation/regions still allows entering a pooled bedMethyl filename.
    await main.getByRole("button", { name: "Change", exact: true }).click();
    await main.getByRole("button", { name: "Browse for Input file" }).click();
    const picker = page.getByRole("dialog", { name: "Choose input file" });
    await picker.getByRole("button", { name: "fixture", exact: true }).click(); // locator-guard: dynamic — temporary fixture folder name
    await picker.getByRole("textbox", { name: "File name" }).fill("pooled.cpg.bedmethyl");
    await picker.getByRole("button", { name: "Use this file name", exact: true }).click();
    assert.equal(await main.getByRole("textbox", { name: "Input file" }).inputValue(), "/fixture/pooled.cpg.bedmethyl");

    // 4. GTEx expression overlap preselects a person's VCF from the Library and shows curated action copy.
    await page.goto(`${url}/next/task/annotate/${helenSlug}?tool=gtex`);
    await main.getByRole("button", { name: "Annotate with GTEx", exact: true }).waitFor();
    await main.getByText("helen.vcf.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture genome filename

    // 5. Unavailable requested operation uses humanised label instead of leaking raw CLI op name.
    await page.goto(`${url}/next/task/save-space?tool=fastq-archive&op=reads%2Frestore`);
    await main.getByText("This version of WGS Extract doesn’t include Restore FASTQ archive for this task.").waitFor();
    assert.equal(await main.getByText("reads/restore").count(), 0); // locator-guard: dynamic — raw CLI op name asserted absent

    // 6. Narrow mobile viewport keeps zero horizontal overflow on curated task pages.
    await page.setViewportSize({ width: 390, height: 844 });
    for (const path of ["/next/task/check?tool=vcf-compare", `/next/task/gene/${helenSlug}?tool=lookup`]) {
      await page.goto(`${url}${path}`);
      await settledBoundingBoxes(page, [main]);
      await assertMainFits(page);
    }
  }
);
