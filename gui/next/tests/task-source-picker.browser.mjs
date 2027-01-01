import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function submitPgs(t, page, url, button) {
  const endpoint = `${url}/v1/ops/health/pgs`;
  const gate = Promise.withResolvers();
  t.after(gate.resolve);
  const holdPost = async (route) => {
    if (route.request().method() === "POST") await gate.promise;
    await route.fallback();
  };
  await page.route(endpoint, holdPost);
  const submitted = page.waitForResponse(
    (response) => response.url() === endpoint && response.request().method() === "POST"
  );
  void submitted.catch(() => undefined);
  try {
    await button.and(page.locator(":enabled")).click();
    gate.resolve();
    await (await submitted).finished();
  } finally {
    gate.resolve();
    await page.unroute(endpoint, holdPost);
  }
}

const fixtureLibrary = {
  people: [
    {
      id: "byron-1",
      name: "Byron",
      files: [
        {
          id: "byron-cram",
          name: "byron.cram",
          path: "/data/byron.cram",
          tag: "CRAM",
          build: "hg38",
          ref: "hs38DH",
          depth: 32.4,
          size_gb: 18.2,
          status: "ready",
        },
        {
          id: "byron-vcf",
          name: "byron_calls.vcf.gz",
          path: "/data/byron_calls.vcf.gz",
          tag: "VCF",
          build: "hg38",
          sex: "male",
          size_gb: 1.4,
          status: "ready",
        },
      ],
    },
    {
      id: "ken-2",
      name: "Ken McDonald",
      files: [
        {
          id: "ken-cram",
          name: "person-aligned.cram",
          path: "/data/person-aligned.cram",
          tag: "CRAM",
          build: "hg19",
          depth: 28.5,
          size_gb: 16.0,
          status: "ready",
        },
        {
          id: "ken-vcf",
          name: "ken_hg19.vcf.gz",
          path: "/data/ken_hg19.vcf.gz",
          tag: "VCF",
          build: "GRCh37",
          size_gb: 1.1,
          status: "ready",
        },
        {
          id: "ken-unsorted",
          name: "ken_unsorted.bam",
          path: "/data/ken_unsorted.bam",
          tag: "BAM",
          build: "hg38",
          size_gb: 22.0,
          status: "needs_fix",
          readiness: { coordinate_sorted: false },
        },
      ],
    },
    {
      id: "ladan-3",
      name: "Ladan",
      files: [
        {
          id: "ladan-fastq",
          name: "ladan_R1.fastq.gz",
          path: "/data/ladan_R1.fastq.gz",
          tag: "FASTQ",
          size_gb: 25.0,
          status: "ready",
        },
      ],
    },
  ],
  unassigned: [
    {
      id: "orphan-cfasta",
      name: "unassigned_t2t.cfa.gz",
      path: "/data/unassigned_t2t.cfa.gz",
      tag: "cFASTA",
      build: "t2t",
      size_gb: 0.9,
      status: "ready",
    },
    {
      id: "orphan-vcf",
      name: "unassigned_hg38.vcf.gz",
      path: "/data/unassigned_hg38.vcf.gz",
      tag: "VCF",
      build: "hg38",
      size_gb: 1.0,
      status: "ready",
    },
  ],
};

const pgsOp = {
  summary: "Fixture operation",
  certification: "Tested",
  command: "fixture",
  op: "health/pgs",
  kind: "job",
  params: {
    properties: {
      input: { type: "string", format: "path" },
      build: { type: "string", enum: ["GRCh37", "GRCh38"] },
      trait: { type: "string" },
      scoring_file: { type: "string", format: "path" },
    },
    required: ["input", "build"],
  },
};

test(
  "task source picker search renders one field in light and dark themes at desktop and narrow widths",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: fixtureLibrary }));
    await page.goto(`${url}/next/task/haplogroups/${slugFor("byron-1")}/${slugFor("byron-cram")}`);
    const changeSource = page.getByRole("button", { name: "Change person or file…" });
    await changeSource.waitFor();
    const main = page.getByRole("main");
    assert.equal(await main.locator(".avatar:visible").count(), 1);
    assert.equal(await main.locator(".guided-source-avatar:visible").count(), 1);
    await changeSource.click();
    const dialog = page.getByRole("dialog", { name: "Choose a person and file" });
    const search = dialog.getByRole("searchbox", {
      name: "Filter by person, file name, format or reference build",
    });
    const person = dialog.getByRole("region", { name: "Byron", exact: true }); // locator-guard: dynamic — fixture person name
    const selected = person.getByRole("button", { name: /byron\.cram/, pressed: true });
    const current = person.getByText("Current", { exact: true });
    for (const theme of ["light", "dark"]) {
      await page.evaluate((value) => (document.documentElement.dataset.theme = value), theme);
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
        await selected.waitFor();
        assert.equal(await current.count(), 0, "The selected file is already marked in its row");
        await search.fill("byron_calls");
        await current.waitFor();
        assert.equal(await selected.count(), 0, "Keep the current person marked when filtering out the file");
        await search.fill("");
        await search.focus();
        const styles = await search.evaluate((input) => {
          const box = input.parentElement;
          const field = input.ownerDocument.defaultView.getComputedStyle(input);
          const wrapper = input.ownerDocument.defaultView.getComputedStyle(box);
          const icon = box.querySelector("svg").getBoundingClientRect();
          const bounds = box.getBoundingClientRect();
          return {
            inputBorder: field.borderTopWidth,
            fontSize: Number.parseFloat(field.fontSize),
            inputBackground: field.backgroundColor,
            inputOutline: field.outlineStyle,
            inputShadow: field.boxShadow,
            wrapperBorder: wrapper.borderTopWidth,
            wrapperBackground: wrapper.backgroundColor,
            wrapperOutline: wrapper.outlineStyle,
            wrapperOutlineWidth: wrapper.outlineWidth,
            overflow: box.scrollWidth > box.clientWidth,
            iconInside: icon.left >= bounds.left && icon.right <= bounds.right,
          };
        });
        if (width === 390)
          assert.ok(
            styles.fontSize >= 16,
            `${theme}/${width}: search font keeps the 16px touch minimum (got ${styles.fontSize}px)`
          );
        assert.equal(styles.inputBorder, "0px", `${theme}/${width}: no inner border`);
        assert.equal(styles.inputBackground, "rgba(0, 0, 0, 0)");
        assert.equal(styles.inputOutline, "none", "Only the wrapper draws the focus indicator");
        assert.equal(styles.inputShadow, "none");
        assert.equal(styles.wrapperBorder, "1px");
        assert.notEqual(styles.wrapperBackground, "rgba(0, 0, 0, 0)");
        assert.equal(styles.wrapperOutline, "solid");
        assert.equal(styles.wrapperOutlineWidth, "2px");
        assert.equal(styles.overflow, false);
        assert.equal(styles.iconInside, true);
        // #2907 C3: no matches retains one accessible clear action and restores search focus.
        await search.fill("no-such-source");
        await dialog.getByText("No people or files match that search.", { exact: true }).waitFor();
        const clear = dialog.getByRole("button", { name: "Clear search", exact: true });
        assert.equal(await clear.count(), 1);
        assert.equal(await clear.isVisible(), true);
        // #2907 C3: the native X is not a second clear target at the input's trailing edge.
        const inputBox = await search.boundingBox();
        assert.ok(inputBox);
        await search.click({ position: { x: inputBox.width - 8, y: inputBox.height / 2 } });
        assert.equal(await search.inputValue(), "no-such-source");
        await clear.click();
        assert.equal(await search.inputValue(), "");
        assert.equal(await search.evaluate((el) => document.activeElement === el), true);
        await dialog.getByRole("heading").first().click();
        assert.equal(
          await search.evaluate(
            (input) => input.ownerDocument.defaultView.getComputedStyle(input.parentElement).outlineStyle
          ),
          "none"
        );
      }
    }
  }
);

test(
  "task library source picker selects people, switches cleanly, and persists unassigned switches across reload",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: fixtureLibrary }));
    await page.route(`${url}/v1/estimate*`, (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], output_bytes: 5_000_000, disk: [] } })
    );

    // 1. Visiting /next/task/microarray (no person in URL) shows Choose from Library…
    await page.goto(`${url}/next/task/microarray`);
    const sourceRegion = page.getByRole("region", { name: "Source file" });
    const chooseBtn = sourceRegion.getByRole("button", { name: "Choose from Library…" });
    await chooseBtn.waitFor();
    await chooseBtn.click();

    const dialog = page.getByRole("dialog", { name: "Choose a person and file" });
    await dialog.waitFor();
    const search = dialog.getByRole("searchbox", {
      name: "Filter by person, file name, format or reference build",
    });
    await search.fill("byron cram");
    const byronChoice = dialog.getByRole("button", { name: /byron\.cram/ });
    await byronChoice.waitFor();
    assert.equal(await dialog.getByRole("button", { name: /person-aligned\.cram/ }).count(), 0);
    await byronChoice.click();

    // Selecting Byron -> byron.cram navigates to Byron's canonical task route & prefills cleanly.
    await page.getByRole("heading", { name: "Microarray files for Byron" }).waitFor(); // locator-guard: dynamic — fixture person name
    assert.match(
      page.url(),
      new RegExp(`/next/task/microarray/byron-${slugFor("byron-1")}/byron-cram-${slugFor("byron-cram")}`)
    );
    await sourceRegion.getByText("byron.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

    // 2. Clicking Change person or file… supports Escape focus return, unavailable reasons, and switching to Ken.
    const changeBtn = sourceRegion.getByRole("button", { name: "Change person or file…" });
    await changeBtn.click();
    await dialog.waitFor();

    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    assert.equal(await changeBtn.evaluate((el) => document.activeElement === el), true);

    await changeBtn.click();
    await dialog.waitFor();
    const showUnavailable = dialog.getByRole("checkbox", { name: /Show unavailable files/ });
    await showUnavailable.check();
    const disabledUnsorted = dialog.getByRole("button", { name: /ken_unsorted\.bam/ });
    await disabledUnsorted.waitFor();
    assert.equal(await disabledUnsorted.isDisabled(), true);

    await dialog.getByRole("button", { name: /person-aligned\.cram/ }).click();
    await page.getByRole("heading", { name: "Microarray files for Ken McDonald" }).waitFor(); // locator-guard: dynamic — fixture person name
    assert.match(
      page.url(),
      new RegExp(`/next/task/microarray/ken-mcdonald-${slugFor("ken-2")}/person-aligned-cram-${slugFor("ken-cram")}`)
    );
    await sourceRegion.getByText("person-aligned.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

    // 3. Switching from person -> unassigned A -> unassigned B updates the canonical URL and survives reload.
    await sourceRegion.getByRole("button", { name: "Change person or file…" }).click();
    await dialog.waitFor();
    await dialog.getByRole("button", { name: /unassigned_t2t\.cfa\.gz/ }).click();
    await page.waitForURL(
      new RegExp(`/next/task/microarray/unassigned/unassigned-t2t-cfa-gz-${slugFor("orphan-cfasta")}`)
    );
    assert.equal(
      await sourceRegion.getByRole("textbox", { name: "Made from" }).inputValue(),
      "/data/unassigned_t2t.cfa.gz"
    );

    await sourceRegion.getByRole("button", { name: "Choose from Library…" }).click();
    await dialog.waitFor();
    await dialog.getByRole("button", { name: /unassigned_hg38\.vcf\.gz/ }).click();
    await page.waitForURL(
      new RegExp(`/next/task/microarray/unassigned/unassigned-hg38-vcf-gz-${slugFor("orphan-vcf")}`)
    );
    assert.equal(
      await sourceRegion.getByRole("textbox", { name: "Made from" }).inputValue(),
      "/data/unassigned_hg38.vcf.gz"
    );

    await page.reload();
    await sourceRegion.getByText("unassigned_hg38.vcf.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    assert.equal(
      await sourceRegion.getByRole("textbox", { name: "Made from" }).inputValue(),
      "/data/unassigned_hg38.vcf.gz"
    );

    // Check narrow mobile viewport has zero horizontal overflow.
    await page.setViewportSize({ width: 390, height: 844 });
    await assertMainFits(page);
  }
);

test(
  "#3277: the source picker shows only the current Windows case match and cancels lookup on close",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    const library = globalThis.structuredClone(fixtureLibrary);
    library.people[0].files[0].path = "D:\\Data\\byron.cram";
    library.people[1].files[0].path = "D:\\Data\\person-aligned.cram";
    await page.route(`${url}/v1/library*`, (route) =>
      route.fulfill({ headers: { "X-WGSE-Picker-Scope": "scope-1" }, json: library })
    );
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
      globalThis.pickerRequests = [];
      const fetch = globalThis.fetch.bind(globalThis);
      globalThis.fetch = (input, init) => {
        if (new URL(input, globalThis.location.href).pathname !== "/api/next/library/picker-match") {
          return fetch(input, init);
        }
        // Let a delayed response body finish even after the request has been canceled.
        const reply = Promise.withResolvers();
        const request = { method: init.method, body: JSON.parse(init.body), signal: init.signal, reply };
        globalThis.pickerRequests.push(request);
        return Promise.resolve({ ok: true, json: () => reply.promise });
      };
    });
    await page.goto(`${url}/next/task/microarray`);
    const source = page.getByRole("region", { name: "Source file" });
    const input = source.getByRole("textbox", { name: "Made from" });
    const alias = "D:\\Data\\BYRON.cram";
    await input.fill(alias);
    const field = await input.elementHandle();
    await source.getByRole("button", { name: "Choose from Library…" }).click();
    const dialog = page.getByRole("dialog", { name: "Choose a person and file" });
    await dialog.getByRole("button", { name: /byron\.cram/ }).waitFor();
    const ticks = dialog.getByRole("button", { pressed: true });
    assert.deepEqual(
      await page.evaluate(() => globalThis.pickerRequests.map(({ method, body }) => ({ method, body }))),
      [{ method: "POST", body: { path: alias, person_id: "", scope: "scope-1" } }]
    );
    assert.equal(await ticks.count(), 0);
    const reply = (index) =>
      page.evaluate(async (i) => {
        globalThis.pickerRequests[i].reply.resolve({ file_id: "byron-cram", person_id: "byron-1" });
        await new Promise((resolve) => globalThis.requestAnimationFrame(resolve));
      }, index);
    await reply(0);
    assert.equal(await dialog.getByRole("button", { name: /byron\.cram/, pressed: true }).count(), 1);
    assert.equal(await ticks.count(), 1);
    assert.equal(await field.inputValue(), alias);

    // Update the bound source behind the modal without closing or remounting the dialog.
    const changePath = (path) =>
      field.evaluate((el, value) => {
        el.value = value;
        el.dispatchEvent(new globalThis.Event("input", { bubbles: true }));
      }, path);
    const previous = "D:\\Data\\Byron.cram";
    await changePath(previous);
    assert.equal(await ticks.count(), 0);
    const other = "D:\\Data\\PERSON-ALIGNED.cram";
    await changePath(other);
    const paths = await page.evaluate(() => globalThis.pickerRequests.map(({ body }) => body.path));
    assert.deepEqual(paths, [alias, previous, other]);
    await reply(1);
    assert.equal(await ticks.count(), 0, "a late reply must not tick the previous file");
    assert.equal(await page.evaluate(() => globalThis.pickerRequests[2].signal.aborted), false);
    await dialog.evaluate((el) => {
      globalThis.pickerClosed = new Promise((resolve) => el.addEventListener("close", () => resolve(), { once: true }));
    });
    await page.keyboard.press("Escape");
    await page.evaluate(() => globalThis.pickerClosed);
    assert.equal(await page.evaluate(() => globalThis.pickerRequests[2].signal.reason?.name), "AbortError");
    assert.equal(await input.inputValue(), other);
  }
);

test(
  "ToolForm primary From Library… updates URL and job origin, excludes non-genome fields/FASTQ, and preserves manual overrides across switches",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const submittedOrigins = [];
    await page.route(`${url}/api/next/settings*`, (route) =>
      route.fulfill({ json: { remote: false, values: { use_type: "personal" } } })
    );
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: fixtureLibrary }));
    await page.route(`${url}/v1/ops`, (route) => route.fulfill({ json: { ops: [pgsOp] } }));
    await page.route(`${url}/v1/ops/health/pgs`, async (route) => {
      if (route.request().method() === "POST") {
        submittedOrigins.push({
          origin: route.request().headers()["x-wgse-origin"],
          params: route.request().postDataJSON(),
        });
        return route.fulfill({ status: 202, json: { id: "pgs-job-1", op: "health/pgs", status: "running" } });
      }
      return route.fulfill({ json: pgsOp });
    });
    await page.route(`${url}/v1/system`, (route) =>
      route.fulfill({ json: { architecture: null, logical_cpus: 4, memory_bytes: null, gpu: null } })
    );
    await page.route(`${url}/v1/estimate*`, (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
    );

    // Arriving at /next/task/pgs/<byron> auto-prefills Byron's GRCh38 VCF and auto-selects GRCh38.
    await page.goto(`${url}/next/task/pgs/${slugFor("byron-1")}`);
    const buildGroup = page.getByRole("group", { name: "Reference build" });
    const grch38Radio = buildGroup.getByRole("radio", { name: "GRCh38", exact: true });
    const grch37Radio = buildGroup.getByRole("radio", { name: "GRCh37", exact: true });
    await buildGroup.getByRole("radio", { name: "GRCh38", exact: true, checked: true }).waitFor();
    assert.equal(await grch38Radio.isChecked(), true);

    // Non-genome path field (Scoring file TSV) keeps Browse but hides From Library….
    await page.getByText("Custom file", { exact: true }).click();
    assert.equal(
      await page.getByRole("button", { name: "Browse for Scoring file", exact: true }).count(), // locator-guard: dynamic — composed PathPicker aria-label
      1
    );
    assert.equal(await page.getByRole("button", { name: /From Library.*Scoring file/ }).count(), 0);
    await page.getByText("Curated trait", { exact: true }).click();

    // Header picker strictly uses active op primary formats (VCF/cFASTA) and NEVER offers FASTQ.
    const main = page.getByRole("main");
    assert.equal(await main.locator(".avatar:visible").count(), 1);
    assert.equal(await main.locator(".task-person-avatar:visible").count(), 1);
    await page.getByRole("button", { name: "Change person or file…" }).click();
    const headerDialog = page.getByRole("dialog", { name: "Choose a person and file" });
    await headerDialog.waitFor();
    assert.equal(await headerDialog.getByRole("button", { name: /ladan_R1\.fastq\.gz/ }).count(), 0);
    await headerDialog.getByRole("checkbox", { name: /Show unavailable files/ }).check();
    const fastqRow = headerDialog.getByRole("button", { name: /ladan_R1\.fastq\.gz/ });
    await fastqRow.waitFor();
    assert.equal(await fastqRow.isDisabled(), true);
    await page.keyboard.press("Escape");
    await headerDialog.waitFor({ state: "hidden" });

    // Primary Input file From Library… immediately switches URL to Ken McDonald and auto-updates build to GRCh37.
    const sourceSection = page.getByRole("region", { name: "Source" });
    await sourceSection.getByRole("button", { name: "Change" }).click();
    await sourceSection.getByRole("button", { name: /From Library/ }).click();

    const fieldDialog = page.getByRole("dialog", { name: /Choose/ });
    await fieldDialog.waitFor();
    await fieldDialog.getByRole("button", { name: /ken_hg19\.vcf\.gz/ }).click();

    await page.waitForURL(
      new RegExp(`/next/task/pgs/ken-mcdonald-${slugFor("ken-2")}/ken-hg19-vcf-gz-${slugFor("ken-vcf")}`)
    );
    await buildGroup.getByRole("radio", { name: "GRCh37", exact: true, checked: true }).waitFor();
    assert.equal(await grch37Radio.isChecked(), true);

    // Submitting attributes the job ONLY to Ken McDonald (never Byron).
    await page.getByLabel("Trait", { exact: true }).selectOption("height"); // locator-guard: dynamic — PGS recipe field label
    const runBtn = page.getByRole("button", { name: "Calculate scores", exact: true }); // locator-guard: dynamic — PGS recipe action label
    await submitPgs(t, page, url, runBtn);
    assert.equal(submittedOrigins.length, 1);
    const originHeader = JSON.parse(decodeURIComponent(submittedOrigins[0].origin));
    assert.deepEqual(originHeader.people, ["Ken McDonald"]);
    assert.equal(submittedOrigins[0].params.build, "GRCh37");

    // Manual override of Reference build survives switching back to Byron's GRCh38 VCF!
    await page.goto(`${url}/next/task/pgs/${slugFor("ken-2")}/${slugFor("ken-vcf")}`);
    await buildGroup.getByRole("radio", { name: "GRCh37", exact: true, checked: true }).waitFor();
    assert.equal(await grch37Radio.isChecked(), true);
    await buildGroup.getByText("GRCh38", { exact: true }).click();
    await page.getByLabel("Trait", { exact: true }).selectOption("height"); // locator-guard: dynamic — PGS recipe field label
    assert.equal(await grch38Radio.isChecked(), true);

    // Switch via header picker to Byron's GRCh38 VCF, then back to Ken's GRCh37 VCF: manual GRCh38 override stays!
    await page.getByRole("button", { name: "Change person or file…" }).click();
    await headerDialog.waitFor();
    await headerDialog.getByRole("button", { name: /byron_calls\.vcf\.gz/ }).click();
    await page.waitForURL(
      new RegExp(`/next/task/pgs/byron-${slugFor("byron-1")}/byron-calls-vcf-gz-${slugFor("byron-vcf")}`)
    );
    await buildGroup.getByRole("radio", { name: "GRCh38", exact: true, checked: true }).waitFor();
    assert.equal(await grch38Radio.isChecked(), true);
    assert.equal(await page.getByLabel("Trait", { exact: true }).inputValue(), "height"); // locator-guard: dynamic — PGS recipe field label

    // Switch from Byron (with manual GRCh38 override) back to Ken (GRCh37 file): manual GRCh38 override STILL survives!
    await page.getByRole("button", { name: "Change person or file…" }).click();
    await headerDialog.waitFor();
    await headerDialog.getByRole("button", { name: /ken_hg19\.vcf\.gz/ }).click();
    await page.waitForURL(
      new RegExp(`/next/task/pgs/ken-mcdonald-${slugFor("ken-2")}/ken-hg19-vcf-gz-${slugFor("ken-vcf")}`)
    );
    await buildGroup.getByRole("radio", { name: "GRCh38", exact: true, checked: true }).waitFor();
    assert.equal(await grch38Radio.isChecked(), true);
    assert.equal(await page.getByLabel("Trait", { exact: true }).inputValue(), "height"); // locator-guard: dynamic — PGS recipe field label
  }
);

test(
  "remote read-only sessions hide all Library picker launchers even with a populated catalog",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.route(`${url}/api/next/settings*`, (route) => route.fulfill({ json: { remote: true, values: {} } }));
    await page.route(`${url}/api/next/library*`, (route) => route.fulfill({ json: fixtureLibrary }));
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: fixtureLibrary }));
    await page.route(`${url}/v1/ops`, (route) => route.fulfill({ json: { ops: [pgsOp] } }));
    await page.route(`${url}/v1/ops/health/pgs`, (route) => route.fulfill({ json: pgsOp }));
    await page.route(`${url}/v1/system`, (route) =>
      route.fulfill({ json: { architecture: null, logical_cpus: 4, memory_bytes: null, gpu: null } })
    );

    // Direct remote URL on guided task (without person)
    await page.goto(`${url}/next/task/microarray`);
    await page.getByRole("region", { name: "Source file" }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Choose from Library…" }).count(), 0);
    assert.equal(await page.getByRole("button", { name: "Change person or file…" }).count(), 0);

    // Direct remote URL on guided task (with person)
    await page.goto(`${url}/next/task/microarray/${slugFor("byron-1")}`);
    await page.getByRole("heading", { name: "Microarray files for Byron" }).waitFor(); // locator-guard: dynamic — fixture person name
    assert.equal(await page.getByRole("button", { name: "Change person or file…" }).count(), 0);
    assert.equal(await page.locator("dialog.library-source-dialog").count(), 0);

    // Direct remote URL on ToolForm task
    await page.goto(`${url}/next/task/pgs/${slugFor("byron-1")}`);
    const sourceSection = page.getByRole("region", { name: "Source" });
    await sourceSection.waitFor();
    assert.equal(await page.getByRole("main").locator("header .task-avatar:visible").count(), 1);
    await sourceSection.getByRole("button", { name: "Change" }).click();
    assert.equal(await page.getByRole("button", { name: "Change person or file…" }).count(), 0);
    assert.equal(await page.getByRole("button", { name: /From Library/ }).count(), 0);
    assert.equal(await page.locator("dialog.library-source-dialog").count(), 0);
  }
);

test(
  "Library metadata refresh invalidates an in-flight preflight estimate so Run never submits a stale build",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });

    let libraryCalls = 0;
    await page.route(`${url}/api/next/settings*`, (route) =>
      route.fulfill({ json: { remote: false, values: { use_type: "personal" } } })
    );
    await page.route(`${url}/v1/library*`, (route) => {
      libraryCalls += 1;
      const updated = JSON.parse(JSON.stringify(fixtureLibrary));
      const byronVcf = updated.people[0].files[1];
      if (libraryCalls === 1) {
        byronVcf.build = "hg38";
        byronVcf.sex_refreshing = true;
      } else {
        byronVcf.build = "GRCh37";
        byronVcf.sex_refreshing = false;
      }
      return route.fulfill({ json: updated });
    });

    const estimateBuilds = [];
    let markFirstEstimateStarted;
    let releaseFirstEstimate;
    const firstEstimateStarted = new Promise((resolve) => {
      markFirstEstimateStarted = resolve;
    });
    await page.route(`${url}/v1/estimate*`, async (route) => {
      const { params } = route.request().postDataJSON();
      estimateBuilds.push(params.build);
      if (estimateBuilds.length === 1) {
        markFirstEstimateStarted();
        await new Promise((done) => {
          releaseFirstEstimate = done;
        });
        try {
          await route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } });
        } catch {
          // The in-flight estimate was aborted when the Library metadata refresh invalidated it.
        }
        return;
      }
      await route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } });
    });

    const submitted = [];
    await page.route(`${url}/v1/ops`, (route) => route.fulfill({ json: { ops: [pgsOp] } }));
    await page.route(`${url}/v1/ops/health/pgs`, (route) => {
      if (route.request().method() === "POST") {
        submitted.push(route.request().postDataJSON());
        return route.fulfill({ status: 202, json: { id: "pgs-fresh-1", op: "health/pgs", status: "running" } });
      }
      return route.fulfill({ json: pgsOp });
    });
    await page.route(`${url}/v1/system`, (route) =>
      route.fulfill({ json: { architecture: null, logical_cpus: 4, memory_bytes: null, gpu: null } })
    );

    await page.goto(`${url}/next/task/pgs/${slugFor("byron-1")}`);
    const buildGroup = page.getByRole("group", { name: "Reference build" });
    const grch38Radio = buildGroup.getByRole("radio", { name: "GRCh38", exact: true });
    const grch37Radio = buildGroup.getByRole("radio", { name: "GRCh37", exact: true });
    await buildGroup.getByRole("radio", { name: "GRCh38", exact: true, checked: true }).waitFor();
    assert.equal(await grch38Radio.isChecked(), true);

    await page.getByLabel("Trait", { exact: true }).selectOption("height"); // locator-guard: dynamic — PGS recipe field label
    await firstEstimateStarted;
    assert.equal(estimateBuilds[0], "GRCh38");

    // Wait for the background Library metadata refresh to arrive and update build to GRCh37 while estimate #1 is still in flight.
    await page.waitForFunction(() => {
      const checked = document.querySelector('#tool-field-build input[type="radio"]:checked');
      return checked && checked.value === "GRCh37";
    });
    assert.equal(await grch37Radio.isChecked(), true);

    // Release the stale GRCh38 estimate response; it must NOT enable Run with GRCh38.
    releaseFirstEstimate();

    // Fresh GRCh37 estimate runs and enables Run with GRCh37.
    const runBtn = page.getByRole("button", { name: "Calculate scores", exact: true }); // locator-guard: dynamic — PGS recipe action label
    await submitPgs(t, page, url, runBtn);
    assert.equal(submitted.length, 1);
    assert.equal(submitted[0].build, "GRCh37");
    assert.ok(estimateBuilds.includes("GRCh37"), `Expected fresh GRCh37 estimate, saw ${estimateBuilds.join(", ")}`);
  }
);

test(
  "R3 edge cases: re-picking already-routed file after manual path edit, preserving recipe mode across switch, and multi-source reads/merge header picker",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const mergeReadsOp = {
      summary: "Fixture operation",
      certification: "Tested",
      command: "fixture",
      op: "reads/merge",
      kind: "job",
      params: {
        properties: {
          inputs: { type: "array", items: { type: "string", format: "path" }, minItems: 2 },
          output: { type: "string", format: "path" },
        },
        required: ["inputs", "output"],
      },
    };
    const submittedPgs = [];
    await page.route(`${url}/api/next/settings*`, (route) =>
      route.fulfill({ json: { remote: false, values: { use_type: "personal" } } })
    );
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: fixtureLibrary }));
    await page.route(`${url}/v1/ops`, (route) => route.fulfill({ json: { ops: [pgsOp, mergeReadsOp] } }));
    await page.route(`${url}/v1/ops/health/pgs`, (route) => {
      if (route.request().method() === "POST") {
        submittedPgs.push(route.request().postDataJSON());
        return route.fulfill({
          status: 202,
          json: { id: `pgs-r3-${submittedPgs.length}`, op: "health/pgs", status: "running" },
        });
      }
      return route.fulfill({ json: pgsOp });
    });
    await page.route(`${url}/v1/ops/reads/merge`, (route) => route.fulfill({ json: mergeReadsOp }));
    await page.route(`${url}/v1/system`, (route) =>
      route.fulfill({ json: { architecture: null, logical_cpus: 4, memory_bytes: null, gpu: null } })
    );
    await page.route(`${url}/v1/estimate*`, (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
    );

    // 1. Manually edit primary path on already-routed canonical URL, then re-pick the same routed file via From Library….
    const canonicalByronPgs = `${url}/next/task/pgs/byron-${slugFor("byron-1")}/byron-calls-vcf-gz-${slugFor("byron-vcf")}?tool=pgs`;
    await page.goto(canonicalByronPgs);
    const buildGroup = page.getByRole("group", { name: "Reference build" });
    await buildGroup.getByRole("radio", { name: "GRCh38", exact: true, checked: true }).waitFor();

    const sourceSection = page.getByRole("region", { name: "Source" });
    await sourceSection.getByRole("button", { name: "Change" }).click();
    const inputBox = sourceSection.getByRole("textbox");
    await inputBox.fill("/data/manual_hg19.vcf.gz");
    await buildGroup.getByRole("radio", { name: "GRCh37", exact: true, checked: true }).waitFor();

    await sourceSection.getByRole("button", { name: /From Library/ }).click();
    const fieldDialog = page.getByRole("dialog", { name: /Choose/ });
    await fieldDialog.waitFor();
    await fieldDialog.getByRole("button", { name: /byron_calls\.vcf\.gz/ }).click();

    assert.equal(page.url(), canonicalByronPgs);
    assert.equal(await inputBox.inputValue(), "/data/byron_calls.vcf.gz");
    await buildGroup.getByRole("radio", { name: "GRCh38", exact: true, checked: true }).waitFor();

    await page.getByLabel("Trait", { exact: true }).selectOption("height"); // locator-guard: dynamic — PGS recipe field label
    const runBtn = page.getByRole("button", { name: "Calculate scores", exact: true }); // locator-guard: dynamic — PGS recipe action label
    await submitPgs(t, page, url, runBtn);
    assert.equal(submittedPgs.length, 1);
    assert.equal(submittedPgs[0].input, "/data/byron_calls.vcf.gz");
    assert.equal(submittedPgs[0].build, "GRCh38");

    // 2. Populate Trait, then switch mode to Custom file + fill scoring_file, then switch person -> Custom file stays active & submits scoring_file.
    await page.goto(`${url}/next/task/pgs/${slugFor("byron-1")}/${slugFor("byron-vcf")}`);
    await buildGroup.getByRole("radio", { name: "GRCh38", exact: true, checked: true }).waitFor();
    await page.getByLabel("Trait", { exact: true }).selectOption("height"); // locator-guard: dynamic — PGS recipe field label
    await page.getByText("Custom file", { exact: true }).click();
    await page.getByRole("textbox", { name: "Scoring file" }).fill("/data/custom_weights.tsv");

    await page.getByRole("button", { name: "Change person or file…" }).click();
    const headerDialog = page.getByRole("dialog", { name: "Choose a person and file" });
    await headerDialog.waitFor();
    await headerDialog.getByRole("button", { name: /ken_hg19\.vcf\.gz/ }).click();
    await page.waitForURL(
      new RegExp(`/next/task/pgs/ken-mcdonald-${slugFor("ken-2")}/ken-hg19-vcf-gz-${slugFor("ken-vcf")}`)
    );

    await buildGroup.getByRole("radio", { name: "GRCh37", exact: true, checked: true }).waitFor();
    assert.equal(await page.getByRole("textbox", { name: "Scoring file" }).inputValue(), "/data/custom_weights.tsv");
    await submitPgs(t, page, url, runBtn);
    assert.equal(submittedPgs.length, 2);
    assert.equal(submittedPgs[1].input, "/data/ken_hg19.vcf.gz");
    assert.equal(submittedPgs[1].scoring_file, "/data/custom_weights.tsv");
    assert.equal(submittedPgs[1].trait, undefined);

    // 3. Multi-source reads/merge form keeps TaskPage header picker visible with BAM/CRAM formats (not VCF/FASTQ).
    await page.goto(`${url}/next/task/combine-split/${slugFor("byron-1")}?tool=merge-reads`);
    const mergeHeaderBtn = page.getByRole("button", { name: "Change person or file…" });
    await mergeHeaderBtn.waitFor();
    await mergeHeaderBtn.click();
    await headerDialog.waitFor();
    await headerDialog.getByRole("button", { name: /byron\.cram/ }).waitFor();
    assert.equal(await headerDialog.getByRole("button", { name: /byron_calls\.vcf\.gz/ }).count(), 0);
    assert.equal(await headerDialog.getByRole("button", { name: /ladan_R1\.fastq\.gz/ }).count(), 0);
    await page.keyboard.press("Escape");
    await headerDialog.waitFor({ state: "hidden" });
  }
);

test(
  "task library source picker keeps all person groups, file rows, and facts unclipped while scrolling many people",
  { timeout: 45_000 },
  async (t) => {
    const manyPeopleLibrary = {
      people: Array.from({ length: 7 }, (_, i) => ({
        id: `person-${i + 1}`,
        name: `Sample Person ${i + 1}`,
        files: [
          {
            id: `person-${i + 1}-cram`,
            name: `person_${i + 1}_aligned.cram`,
            path: `/data/person_${i + 1}_aligned.cram`,
            tag: "CRAM",
            build: "GRCh38",
            ref: "hs38DH",
            depth: 29.8 + i,
            size_gb: 20.0 + i,
            status: "ready",
          },
          {
            id: `person-${i + 1}-vcf`,
            name: `person_${i + 1}_variants.vcf.gz`,
            path: `/data/person_${i + 1}_variants.vcf.gz`,
            tag: "VCF",
            build: "GRCh38",
            size_gb: 1.5,
            status: "ready",
          },
        ],
      })),
      unassigned: [],
    };
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 700 }, colorScheme: "light" });
    await page.route(`${url}/v1/library*`, (route) => route.fulfill({ json: manyPeopleLibrary }));
    await page.route(`${url}/v1/estimate*`, (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], output_bytes: 5_000_000, disk: [] } })
    );

    await page.goto(`${url}/next/task/microarray`);
    const sourceRegion = page.getByRole("region", { name: "Source file" });
    await sourceRegion.getByRole("button", { name: "Choose from Library…" }).click();

    const dialog = page.getByRole("dialog", { name: "Choose a person and file" });
    await dialog.waitFor();
    const layout = await dialog.evaluate((el) => {
      const body = el.querySelector(".source-picker-body");
      const groups = [...el.querySelectorAll(".source-picker-group")];
      const files = [...el.querySelectorAll(".source-picker-file")];
      const facts = [...el.querySelectorAll(".source-picker-facts")];
      const lastGroup = groups.at(-1);
      if (lastGroup) lastGroup.scrollIntoView({ block: "end" });
      const bodyRect = body?.getBoundingClientRect();
      const lastGroupRect = lastGroup?.getBoundingClientRect();
      const lastGroupFiles = lastGroup ? [...lastGroup.querySelectorAll(".source-picker-file")] : [];
      const lastGroupFacts = lastGroup ? [...lastGroup.querySelectorAll(".source-picker-facts")] : [];
      const fitsInScrollport = (node) => {
        if (!bodyRect) return false;
        const r = node.getBoundingClientRect();
        return r.height > 0 && r.top >= bodyRect.top - 1 && r.bottom <= bodyRect.bottom + 1;
      };
      return {
        bodyScrolls: body ? body.scrollHeight > body.clientHeight : false,
        scrolledDown: body ? body.scrollTop > 0 : false,
        groupCount: groups.length,
        clippedGroups: groups.filter((node) => node.scrollHeight > node.clientHeight + 1).length,
        fileCount: files.length,
        clippedFiles: files.filter((node) => node.scrollHeight > node.clientHeight + 1).length,
        factCount: facts.length,
        clippedFacts: facts.filter((node) => node.scrollHeight > node.clientHeight + 1).length,
        lastGroupVisibleInScrollport: Boolean(lastGroup && lastGroupRect && fitsInScrollport(lastGroup)),
        lastGroupFilesVisible: lastGroupFiles.length === 2 && lastGroupFiles.every(fitsInScrollport),
        lastGroupFactsVisible: lastGroupFacts.length === 2 && lastGroupFacts.every(fitsInScrollport),
      };
    });
    assert.equal(layout.bodyScrolls, true, "Expected .source-picker-body to scroll vertically for 7 people");
    assert.equal(layout.scrolledDown, true, "Expected scrolling the final person card into view to advance scrollTop");
    assert.equal(layout.groupCount, 7, "Expected all 7 person group cards");
    assert.equal(layout.clippedGroups, 0, "Expected zero vertically clipped .source-picker-group cards");
    assert.equal(layout.fileCount, 14, "Expected all 14 file rows across 7 people");
    assert.equal(layout.clippedFiles, 0, "Expected zero vertically clipped .source-picker-file buttons");
    assert.equal(layout.factCount, 14, "Expected all 14 file fact lines");
    assert.equal(layout.clippedFacts, 0, "Expected zero vertically clipped .source-picker-facts lines");
    assert.equal(layout.lastGroupVisibleInScrollport, true, "Expected final person card to fit cleanly in scrollport");
    assert.equal(layout.lastGroupFilesVisible, true, "Expected final person file rows to fit cleanly in scrollport");
    assert.equal(layout.lastGroupFactsVisible, true, "Expected final person facts lines to fit cleanly in scrollport");
    await dialog.getByRole("button", { name: /person_7_variants\.vcf\.gz/ }).click();
    await dialog.waitFor({ state: "hidden" });
  }
);
