import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { assertMainFits, launchBrowser, pressTab, slugFor } from "./browser.mjs";
import { advancePoll } from "./poll-clock.mjs";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w5/", import.meta.url));

async function openPage(t) {
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  t.after(() => assert.deepEqual(pageErrors, [], "DNA-test must not raise browser errors"));
  return page;
}

const installedAadrReferences = () => ({
  status: {
    referenceLibrary: { path: "/fixtures/ref", exists: true },
    referenceGenomeLibrary: { available: true },
    genomes: [],
    annotations: {},
    managedResources: {
      hg38: { "microarray-targets": "installed" },
      hg19: { "microarray-targets": "installed" },
      shared: { aadr: "installed" },
    },
    vepCache: { versions: [] },
  },
  listing: { genomes: [] },
  removalAllowed: false,
  downloadsAvailable: true,
});

async function triggerJobsPoll(page, getPollCount) {
  await advancePoll(page, getPollCount, /\/(?:v1|api\/next)\/jobs(?:\?.*)?$/);
}

test("#2294: triggerJobsPoll waits for held route delivery before checking the poll count", async (t) => {
  const page = await openPage(t);
  const origin = "http://dna-poll.test";
  const endpoint = `${origin}/api/next/jobs`;
  const held = Promise.withResolvers();
  t.after(held.resolve);
  let polls = 0;
  await page.route(`${origin}/`, (route) =>
    route.fulfill({ contentType: "text/html", body: "<main>DNA poll fixture</main>" })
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

test(
  "DNA-test restores a non-first library source and submitted formats after navigation",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.route("**/api/next/references", (route) => route.fulfill({ json: installedAadrReferences() }));
    const outbound = [];
    page.on("request", (request) => {
      if (!request.url().startsWith(`${url}/`)) outbound.push(request.url());
    });

    await page.goto(`${url}/next/task/microarray`);
    const run = page.getByRole("button", { name: "Make the files" });
    assert.equal(await run.isDisabled(), true);
    const customPath = page.getByRole("textbox", { name: "Made from" });
    await customPath.fill("/data/first.vcf");
    const more = page.getByText("All options", { exact: true });
    await more.click();
    const sample = page.getByLabel("VCF sample");
    const reference = page.getByLabel("Reference FASTA");
    await sample.fill("S1");
    await reference.fill("/data/first.fa");
    await customPath.fill("/data/second.vcf");
    assert.equal(await sample.inputValue(), "");
    assert.equal(await reference.inputValue(), "");
    const library = await (await fetch(`${url}/v1/library`)).json();
    const person = library.people.find((person) =>
      person.files.some((file) => file.tag === "BAM" && file.path.startsWith("/") && file.status === "ready")
    );
    const path = "/data/second-source.vcf.bgz";
    person.files.push({
      id: "second-source",
      path,
      name: "second-source.vcf.bgz",
      tag: "VCF",
      build: "T2T CHM13",
      status: "ready",
      size_gb: 1,
    });
    await page.route(`${url}/v1/library`, (route) => route.fulfill({ json: library }));
    await page.route("**/v1/estimate", async (route) => {
      const { op, params } = route.request().postDataJSON();
      if (op !== "microarray/make" || params.input !== path) return route.fallback();
      const response = await route.fetch();
      const estimate = await response.json();
      if (params.ref !== "/data/unknown.fa") estimate.retains_combined_kit = !params.ref;
      return route.fulfill({ response, json: estimate });
    });
    await page.goto(`${url}/next/task/microarray/${slugFor(person.id)}`);
    await page.getByRole("heading", { name: `Microarray files for ${person.name}` }).waitFor();
    assert.equal(await page.getByRole("textbox", { name: "Local file path" }).count(), 0);
    const source = page.getByRole("region", { name: "Source file" });
    await source.getByRole("button", { name: "Change person or file…" }).click();
    await page
      .getByRole("dialog", { name: "Choose a person and file" })
      .getByRole("button", { name: /second-source/ })
      .click();
    await page.getByRole("checkbox", { name: "AADR · 1240K", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    const qualifiedNote = page.getByText(
      "CombinedKit v5 isn’t saved with an AADR panel, except for CHM13/T2T inputs.",
      {
        exact: true,
      }
    );
    const confirmedNote = page.getByText("CombinedKit v5 won’t be saved in this AADR export.", { exact: true });
    const preview = page.getByRole("region", { name: "Output preview" });
    const combinedPreview = preview.getByText(/CombinedKit v5/);
    await combinedPreview.waitFor();
    assert.equal(await qualifiedNote.count(), 0);
    await more.click();
    // An explicit ref changes the estimate despite the library's CHM13 label.
    await reference.fill("/data/custom.fa");
    await confirmedNote.waitFor();
    assert.equal(await combinedPreview.count(), 0);
    await reference.fill("/data/unknown.fa");
    await qualifiedNote.waitFor();
    await run.and(page.locator(":enabled")).waitFor();
    assert.equal(await confirmedNote.count(), 0);
    await reference.clear();
    await combinedPreview.waitFor();
    assert.equal(await qualifiedNote.count(), 0);
    const depth = page.getByLabel("Minimum depth");
    await depth.fill("10");
    await depth.clear();
    await more.click();
    await page.getByRole("button", { name: "Select none" }).click();
    assert.equal(await run.isDisabled(), true);
    await page.getByRole("checkbox", { name: "23andMe · v5", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await preview.getByText(/23andMe · v5/).waitFor();
    await preview.getByText(/CombinedKit v5/).waitFor();
    await preview.getByText("2 microarray files", { exact: true }).waitFor();
    await preview.getByText("Results appear in Jobs.").waitFor();
    await run.and(page.locator(":enabled")).waitFor();
    assert.equal(await preview.getByText(/Unknown|0 bytes|Recheck estimate/i).count(), 0);
    await mkdir(output, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: theme });
      await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
      await page.screenshot({ path: `${output}/dna-test-${theme}.png`, animations: "disabled" });
    }

    const [response] = await Promise.all([
      page.waitForResponse(
        (response) => response.url() === `${url}/v1/ops/microarray/make` && response.request().method() === "POST",
        { timeout: 10_000 }
      ),
      run.and(page.locator(":enabled")).press("Enter"),
    ]);
    assert.equal(response.ok(), true, await response.text());
    assert.equal(response.request().postDataJSON().formats, "23andme_v5");
    assert.equal("download" in response.request().postDataJSON(), false); // #2609: no microarray download
    const job = await response.json();
    const jobLink = page.getByRole("link", { name: /View (job|result)/ });
    assert.equal(await jobLink.getAttribute("href"), `/next/jobs/${job.id}`);
    await page.getByRole("banner").getByRole("link", { name: person.name, exact: true }).click();
    await page.getByRole("heading", { name: person.name, exact: true }).waitFor();
    const exportLink = page
      .getByRole("main")
      .getByRole("link", { name: /^(Make microarray files|Make another export)$/ });
    assert.equal(await exportLink.count(), 1, await page.locator("main").innerText());
    // A person-only link restores the earlier source; a file-specific link can override it.
    await page.evaluate(
      (target) => {
        const view = document.defaultView;
        view.history.pushState(null, "", target);
        view.dispatchEvent(new view.PopStateEvent("popstate"));
      },
      `/next/task/microarray/${slugFor(person.id)}`
    );
    assert.equal(await jobLink.getAttribute("href"), `/next/jobs/${job.id}`);
    await source.getByText("second-source.vcf.bgz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    await preview.getByText("23andMe · v5 · CombinedKit v5").waitFor(); // locator-guard: dynamic — runtime DNA-test format label
    await page.goto(`${url}/next/task/microarray/not-in-library`);
    await page.getByText("This person isn’t available in the library.").waitFor();
    assert.equal(await customPath.count(), 0);
    assert.deepEqual(outbound, []);
  }
);

test("#2907 C10: missing AADR panel owns the matrix Reference data link", async (t) => {
  const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
  const page = await openPage(t);
  for (const state of ["missing", "installed"]) {
    await page.route("**/api/next/references", (route) => {
      const references = installedAadrReferences();
      references.status.managedResources.shared.aadr = state;
      return route.fulfill({ json: references });
    });
    await page.goto(`${url}/next/task/microarray`);
    const matrix = page.getByRole("group", { name: "Which formats do you need?" });
    const panel = matrix.locator(".aadr-panel-bar");
    if (state === "missing") await panel.getByRole("link", { name: "Reference data", exact: true }).waitFor();
    else if (state === "installed") await panel.getByText("AADR SNP panels (HO, 1240K, 2M) are installed.").waitFor();
    const toolbarLink = matrix.locator(".matrix-toolbar").getByRole("link", { name: "Reference data", exact: true });
    assert.equal(await toolbarLink.count(), state === "missing" ? 0 : 1);
    const links = matrix
      .locator(".matrix-toolbar, .aadr-panel-bar")
      .getByRole("link", { name: "Reference data", exact: true });
    assert.equal(await links.count(), 1);
    assert.equal(await links.getAttribute("href"), "/next/references/data");
    await page.unroute("**/api/next/references");
  }
});

test("#2907: matrix data note is keyboard accessible and missing targets stay inline", async (t) => {
  const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
  const page = await openPage(t);
  let targetsMissing = false;
  await page.route("**/api/next/references", (route) => {
    const references = installedAadrReferences();
    references.status.managedResources.hg38["microarray-targets"] = targetsMissing ? "missing" : "installed";
    return route.fulfill({ json: references });
  });
  await page.goto(`${url}/next/task/microarray`);
  const matrix = page.getByRole("group", { name: "Which formats do you need?" });
  const help = matrix.getByRole("button", { name: "About reference data", exact: true });
  const referenceLink = matrix.locator(".matrix-toolbar").getByRole("link", { name: "Reference data", exact: true });
  const tooltip = page.getByRole("tooltip");
  await matrix.getByText("AADR SNP panels (HO, 1240K, 2M) are installed.").waitFor();
  assert.equal(await matrix.getByText(/Uses installed microarray target and AADR reference data/).count(), 0);
  assert.equal(await referenceLink.getAttribute("href"), "/next/references/data");
  const helpBounds = await help.boundingBox();
  assert.ok(helpBounds.width >= 44 && helpBounds.height >= 44, "Reference-data help has a 44px target");
  for (const theme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme: theme });
    await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
    await help.focus();
    await tooltip.getByText(/Uses installed microarray target and AADR reference data/).waitFor();
    assert.equal(await help.getAttribute("aria-expanded"), "true");
    assert.equal(await help.getAttribute("aria-describedby"), await tooltip.getAttribute("id"));
    await help.press("Escape");
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await help.getAttribute("aria-expanded"), "false");
    assert.equal(await help.evaluate((element) => element === document.activeElement), true);
    await pressTab(page);
    assert.equal(await referenceLink.evaluate((element) => element === document.activeElement), true);
  }
  targetsMissing = true;
  await page.reload();
  await matrix.getByText("AADR SNP panels (HO, 1240K, 2M) are installed.").waitFor();
  const missingTargets = matrix.getByRole("status").filter({ hasText: /Microarray target data is missing/ });
  await missingTargets.waitFor();
  assert.equal(await missingTargets.isVisible(), true);
  assert.equal(
    await missingTargets.getByRole("link", { name: "Reference data", exact: true }).getAttribute("href"),
    "/next/references/data"
  );
  await help.focus();
  await tooltip.getByText(/Uses installed microarray target and AADR reference data/).waitFor();
  assert.equal(await tooltip.getByText(/Microarray target data is missing/).count(), 0);
  assert.equal(await help.getAttribute("aria-describedby"), await tooltip.getAttribute("id"));
  await help.press("Escape");
  await pressTab(page);
  assert.equal(await referenceLink.evaluate((element) => element === document.activeElement), true);
  await page.keyboard.press("Enter");
  await page.waitForURL(`${url}/next/references/data`);
});

test(
  "#2201: DNA-test presets, full vendor matrix, and offline AADR opt-in submit expected formats",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.goto(`${url}/next/task/microarray`);
    await page.getByRole("textbox", { name: "Made from" }).fill("/data/matrix.vcf.gz");

    // Default matches Classic's recommended set.
    const combinedV5 = page.getByRole("checkbox", { name: "CombinedKit v5", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    const t23v5 = page.getByRole("checkbox", { name: "23andMe · v5", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    const t23v35 = page.getByRole("checkbox", { name: "23andMe · v3+v5", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    const aadrHo = page.getByRole("checkbox", { name: "AADR · HOv1", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    const aadr1240k = page.getByRole("checkbox", { name: "AADR · 1240K", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    const aadr2m = page.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    assert.equal(await combinedV5.isChecked(), true);
    assert.equal(await t23v5.isChecked(), true);
    assert.equal(await t23v35.isChecked(), true);
    assert.equal(await aadrHo.isDisabled(), true);
    assert.equal(await aadr1240k.isDisabled(), true);
    assert.equal(await aadr2m.isDisabled(), true);

    const matrix = page.getByRole("group", { name: "Which formats do you need?" });
    assert.equal(await matrix.getByRole("checkbox").count(), 34);
    assert.equal(await matrix.getByRole("checkbox", { checked: true }).count(), 3);
    assert.equal(await matrix.getByText(/^Recommended:/).count(), 0); // #2907: recommendations are shown by the preset selection.
    assert.equal(await matrix.getByRole("region").count(), 0);
    const wgse = matrix.getByRole("group", { name: "WGSE", exact: true });
    await wgse.waitFor();
    await matrix.getByRole("group", { name: "Consumer Tests", exact: true }).waitFor();
    await matrix.getByRole("group", { name: "Reich Lab · Research panels", exact: true }).waitFor();

    // Read the browser's computed descriptions, not just the aria-describedby attributes.
    if (page.context().browser().browserType().name() === "chromium") {
      const cdp = await page.context().newCDPSession(page);
      try {
        const { nodes } = await cdp.send("Accessibility.getFullAXTree");
        for (const [name, description] of [
          ["23andMe · v5", undefined],
          ["FamilyTreeDNA · v1", "Build 36 (NCBI36)"],
          ["FTDNA (Y only) · v4y", "Build 38 (GRCh38)"],
          ["SelfDecode · v1", "Build 38 (GRCh38)"],
          [
            "AADR · 2M",
            "AADR formats (HO, 1240K, 2M) are unavailable until the AADR v66.p1 SNP panels (~38 MB) are installed.",
          ],
        ]) {
          assert.equal(await matrix.getByRole("checkbox", { name, exact: true }).count(), 1);
          const checkbox = nodes.find(
            (node) => !node.ignored && node.role?.value === "checkbox" && node.name?.value === name
          );
          assert.ok(checkbox, `Missing checkbox in the Chromium accessibility tree: ${name}`);
          assert.equal(checkbox.description?.value, description, name);
        }
      } finally {
        await cdp.detach();
      }
    }

    const omittedNote = wgse.getByText("CombinedKit v5 isn’t saved with an AADR panel, except for CHM13/T2T inputs.", {
      exact: true,
    });
    assert.equal(await omittedNote.count(), 0);

    // Select all checks all 31 enabled formats and leaves uninstalled AADR panels unchecked/disabled.
    await page.getByRole("button", { name: "Select all" }).click();
    assert.equal(await matrix.getByRole("checkbox", { checked: true }).count(), 31);
    assert.equal(await aadrHo.isChecked(), false);
    assert.equal(await aadr1240k.isChecked(), false);
    assert.equal(await aadr2m.isChecked(), false);
    assert.equal(await aadr2m.isDisabled(), true);
    const preview = page.getByRole("region", { name: "Output preview" });
    await preview
      .getByText("31 microarray files", { exact: true }) // locator-guard: dynamic — composed fixture counts
      .waitFor();
    await assertMainFits(page);

    // Once the unified AADR package is installed, HO, 1240K, and 2M all unlock together.
    await page.route("**/api/next/references", (route) => route.fulfill({ json: installedAadrReferences() }));
    await page.reload();
    await page.getByRole("textbox", { name: "Made from" }).fill("/data/matrix.vcf.gz");
    await aadr1240k.and(page.locator(":enabled")).waitFor();
    assert.equal(await aadrHo.isDisabled(), false);
    assert.equal(await aadr1240k.isDisabled(), false);
    assert.equal(await aadr2m.isDisabled(), false);

    // Select none clears everything and disables Make the files.
    await page.getByRole("button", { name: "Select none" }).click();
    assert.equal(await matrix.getByRole("checkbox", { checked: true }).count(), 0);
    const run = page.getByRole("button", { name: "Make the files" });
    assert.equal(await run.isDisabled(), true);

    // AADR-only selection previews 6 PLINK/EIGENSTRAT files per panel and omits CombinedKit v5.
    await aadr1240k.check();
    await preview.getByText("1 AADR panel (6 PLINK/EIGENSTRAT files)", { exact: true }).waitFor();
    assert.equal(await preview.getByText(/CombinedKit/).count(), 0);
    assert.equal(await omittedNote.count(), 0);
    await aadrHo.check();
    await preview.getByText("2 AADR panels (12 PLINK/EIGENSTRAT files)", { exact: true }).waitFor();
    assert.equal(await preview.getByText(/CombinedKit/).count(), 0);

    // Mixed consumer + AADR omits the implicit CombinedKit v5 as well.
    await page.getByRole("button", { name: "Select none" }).click();
    await t23v5.check();
    await aadr1240k.check();
    await preview.getByText("1 microarray file · 1 AADR panel (6 PLINK/EIGENSTRAT files)", { exact: true }).waitFor(); // locator-guard: dynamic — composed fixture counts
    await preview.getByText("23andMe · v5 · AADR · 1240K", { exact: true }).waitFor(); // locator-guard: dynamic — runtime DNA-test format label
    assert.equal(await preview.getByText(/CombinedKit/).count(), 0);

    // Select recommended restores Classic's 3 recommended formats.
    await page.getByRole("button", { name: "Select recommended" }).click();
    assert.equal(await matrix.getByRole("checkbox", { checked: true }).count(), 3);
    assert.equal(await combinedV5.isChecked(), true);
    assert.equal(await t23v5.isChecked(), true);
    assert.equal(await t23v35.isChecked(), true);

    // Choose alternate vendor revisions plus bundled AADR 1240K opt-in.
    await page.getByRole("button", { name: "Select none" }).click();
    await page.getByRole("checkbox", { name: "CombinedKit v3", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await page.getByRole("checkbox", { name: "AncestryDNA · v2cd", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await page.getByRole("checkbox", { name: "FamilyTreeDNA · v1", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await page.getByRole("checkbox", { name: "FTDNA (Y only) · v4y", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await page.getByRole("checkbox", { name: "MyHeritage · v3", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await page.getByRole("checkbox", { name: "Nucleus Genomics · v1", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await aadr1240k.check();
    await preview.getByText("6 microarray files · 1 AADR panel (6 PLINK/EIGENSTRAT files)", { exact: true }).waitFor(); // locator-guard: dynamic — composed fixture counts

    await page.getByText("All options", { exact: true }).click();
    const invalidSampleEstimates = [];
    await page.route("**/v1/estimate", (route) => {
      const body = route.request().postDataJSON();
      if (body?.params?.aadr_sample_id === "research 01") invalidSampleEstimates.push(body);
      return route.fallback();
    });
    const aadrLabel = page.getByLabel("AADR sample label");
    await aadrLabel.fill("research 01");
    const sampleError = page.locator("#dna-test-aadr-sample-error");
    await sampleError.waitFor();
    assert.match(await sampleError.innerText(), /1–39 ASCII letters, digits, dots, underscores, or hyphens/);
    assert.equal(await aadrLabel.getAttribute("aria-invalid"), "true");
    assert.equal(await aadrLabel.getAttribute("aria-describedby"), "dna-test-aadr-sample-error");
    assert.equal(await run.isDisabled(), true);
    assert.equal(invalidSampleEstimates.length, 0);

    await aadrLabel.fill(" research_01 ");
    await sampleError.waitFor({ state: "hidden" });
    assert.equal(await aadrLabel.getAttribute("aria-invalid"), "false");
    assert.equal(invalidSampleEstimates.length, 0);
    assert.equal(await page.getByRole("radio", { name: "Default (U)", exact: true }).isChecked(), true);
    await page.getByRole("radio", { name: "F", exact: true }).press("Space"); // locator-guard: dynamic — fixture result value

    const [response] = await Promise.all([
      page.waitForResponse(
        (response) => response.url() === `${url}/v1/ops/microarray/make` && response.request().method() === "POST",
        { timeout: 10_000 }
      ),
      run.and(page.locator(":enabled")).click(),
    ]);
    assert.equal(response.ok(), true, await response.text());
    const submitted = response.request().postDataJSON();
    assert.equal(
      submitted.formats,
      "combined_v3,ancestry_v2cd,ftdna_v1_affy,ftdna_v4y,myheritage_v3,nucleus,aadr_1240k"
    );
    assert.equal("download" in submitted, false); // #2609: no microarray download
    assert.equal(submitted.aadr_sample_id, "research_01");
    assert.equal(submitted.aadr_sex, "F");

    // Locking the form after submission preserves checked state on submitted checkboxes while keeping AADR 2M unchecked.
    await page
      .locator(".guided-action")
      .getByRole("link", { name: /View (job|result)/ })
      .waitFor();
    assert.equal(await matrix.getByRole("checkbox", { checked: true }).count(), 7);
    assert.equal(await aadr1240k.isDisabled(), true);
    assert.equal(await aadr1240k.isChecked(), true);
    assert.equal(await page.getByRole("checkbox", { name: "AncestryDNA · v2cd", exact: true }).isChecked(), true); // locator-guard: dynamic — runtime DNA-test format label
    assert.equal(await aadr2m.isDisabled(), true);
    assert.equal(await aadr2m.isChecked(), false);
  }
);

test(
  "#2201: AADR 2M stays gated offline until explicitly installed via DownloadConsent and surfaces missing microarray-targets",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    let aadrState = "missing";
    let consentMode = "blocked";
    const approvals = [];
    await page.route("**/api/next/references", (route) =>
      route.fulfill({
        json: {
          status: {
            referenceLibrary: { path: "/fixtures/ref", exists: true },
            referenceGenomeLibrary: { available: true },
            genomes: [],
            annotations: {},
            managedResources: {
              hg38: { "microarray-targets": "missing" },
              hg19: { "microarray-targets": "installed" },
              shared: { aadr: aadrState },
            },
            vepCache: { versions: [] },
          },
          listing: { genomes: [] },
          removalAllowed: false,
          downloadsAvailable: true,
        },
      })
    );
    await page.route("**/api/next/references/download", (route) => {
      const payload = route.request().postDataJSON();
      assert.equal(payload.kind, "resource");
      assert.equal(payload.id, "aadr");
      if (payload.approval) {
        approvals.push(payload.approval);
        aadrState = "installed";
        return route.fulfill({ json: { job: { id: "aadr-install-job" } } });
      }
      return route.fulfill({
        json: {
          consent: {
            mode: consentMode,
            approval: consentMode === "blocked" ? undefined : "aadr-ticket-1",
            origins: ["https://dataverse.harvard.edu"],
            folders: ["/fixtures/library/aadr"],
            files: ["v66.p1_2m.snp"],
            downloadBytes: 135_000_000,
          },
        },
      });
    });
    let perJobStreams = 0;
    await page.route("**/v1/jobs/*/events", (route) => {
      perJobStreams += 1;
      return route.abort();
    });
    await page.route("**/api/next/jobs?detail=1*", (route) =>
      route.fulfill({
        json: {
          complete: true,
          jobs: approvals.length
            ? [{ id: "aadr-install-job", op: "data/get", lane: "download", status: "succeeded", created: "2026-01-01" }]
            : [],
        },
      })
    );
    await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
    const submittedBodies = [];
    await page.route("**/v1/ops/microarray/make", async (route) => {
      if (route.request().method() === "GET")
        return route.fulfill({
          json: {
            kind: "job",
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op: "microarray/make",
            params: { properties: {} },
          },
        });
      submittedBodies.push(route.request().postDataJSON());
      await route.fulfill({ status: 202, json: { id: route.request().headers()["x-wgse-job-id"] } });
    });

    await page.goto(`${url}/next/task/microarray`);
    const missingTargets = page.getByRole("status").filter({ hasText: /Microarray target data is missing/ });
    await missingTargets.waitFor();
    const refLink = missingTargets.getByRole("link", { name: "Reference data", exact: true });
    assert.equal(await refLink.getAttribute("href"), "/next/references/data");

    const aadr2m = page.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    assert.equal(await aadr2m.isDisabled(), true);

    const install = page.getByRole("button", { name: "Install AADR SNP panels…" });
    await install.click();
    const dialog = page.getByRole("dialog", { name: "Download AADR v66.p1 SNP panels (HO, 1240K, 2M)?" });
    await dialog.getByText("https://dataverse.harvard.edu", { exact: true }).waitFor(); // locator-guard: dynamic — runtime URL
    await dialog.getByRole("link", { name: "Open Settings" }).waitFor();
    assert.equal(await dialog.getByRole("button", { name: "Allow and download" }).count(), 0);
    await dialog.getByRole("button", { name: "Cancel" }).click();
    assert.deepEqual(approvals, []);

    consentMode = "low";
    await install.click();
    await dialog.getByRole("button", { name: "Allow and download" }).click();
    await dialog.waitFor({ state: "hidden" });
    assert.deepEqual(approvals, ["aadr-ticket-1"]);

    // Once the install job finishes and inventory refreshes, AADR 2M unlocks.
    await aadr2m.and(page.locator(":enabled")).waitFor();
    assert.equal(await aadr2m.getAttribute("aria-describedby"), null);
    await page.getByText("AADR SNP panels (HO, 1240K, 2M) are installed.").waitFor();

    await page.getByRole("button", { name: "Select all" }).click();
    const matrix = page.getByRole("group", { name: "Which formats do you need?" });
    assert.equal(await matrix.getByRole("checkbox", { checked: true }).count(), 34);
    assert.equal(await aadr2m.isChecked(), true);

    await page.getByRole("button", { name: "Select none" }).click();
    await aadr2m.check();
    await page.getByRole("textbox", { name: "Made from" }).fill("/data/aadr.vcf.gz");
    await page.getByRole("button", { name: "Make the files" }).and(page.locator(":enabled")).click();
    await page.locator(".guided-action").getByRole("link", { name: "View job" }).waitFor();
    assert.equal(await aadr2m.isDisabled(), true);
    assert.equal(await aadr2m.isChecked(), true);
    assert.equal(submittedBodies.length, 1);
    assert.equal(perJobStreams, 0, "AADR installs must subscribe to the shared jobs store");
    assert.equal(submittedBodies[0].formats, "aadr_2m");
    assert.equal("download" in submittedBodies[0], false); // #2609: no microarray download
  }
);

test(
  "#2201: unsuccessful AADR 2M install states replace pending status and retain the job link",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const cases = [
      { terminal: "failed", jobId: "aadr-fail-1", text: /installation failed/i, role: "alert" },
      { terminal: "cancelled", jobId: "aadr-cancel-2", text: /installation was stopped/i, role: "status" },
      { terminal: "interrupted", jobId: "aadr-interrupt-3", text: /installation was interrupted/i, role: "alert" },
    ];
    let index = 0;
    const installedJobs = [];
    await page.route("**/api/next/jobs?detail=1*", (route) =>
      route.fulfill({ json: { jobs: installedJobs, complete: true } })
    );
    await page.route("**/api/next/references", (route) =>
      route.fulfill({
        json: {
          status: {
            referenceLibrary: { path: "/fixtures/ref", exists: true },
            referenceGenomeLibrary: { available: true },
            genomes: [],
            annotations: {},
            managedResources: {
              hg38: { "microarray-targets": "installed" },
              hg19: { "microarray-targets": "installed" },
              shared: { aadr: "missing" },
            },
            vepCache: { versions: [] },
          },
          listing: { genomes: [] },
          removalAllowed: false,
          downloadsAvailable: true,
        },
      })
    );
    await page.route("**/api/next/references/download", (route) => {
      const payload = route.request().postDataJSON();
      const current = cases[index];
      if (payload.approval) {
        installedJobs.push({
          id: current.jobId,
          op: "data/get",
          lane: "download",
          status: current.terminal,
          created: "2026-01-01",
        });
        return route.fulfill({ json: { job: { id: current.jobId } } });
      }
      return route.fulfill({
        json: {
          consent: {
            mode: "low",
            approval: `ticket-${current.jobId}`,
            origins: ["https://dataverse.harvard.edu"],
            folders: ["/fixtures/library/aadr"],
            files: ["v66.p1_2m.snp"],
            downloadBytes: 135_000_000,
          },
        },
      });
    });
    await page.route("**/api/next/jobs/aadr-*", (route) => {
      const current = installedJobs.find((job) => new URL(route.request().url()).pathname.endsWith(`/${job.id}`));
      assert.ok(current, "the submitted install job must exist before its targeted lookup");
      return route.fulfill({ json: current });
    });

    await page.goto(`${url}/next/task/microarray`);
    const aadr2m = page.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    const install = page.getByRole("button", { name: "Install AADR SNP panels…" });
    const bar = page.locator(".aadr-panel-bar");

    for (let i = 0; i < cases.length; i++) {
      index = i;
      const current = cases[i];
      await install.click();
      const dialog = page.getByRole("dialog", { name: "Download AADR v66.p1 SNP panels (HO, 1240K, 2M)?" });
      await dialog.getByRole("button", { name: "Allow and download" }).click();
      await dialog.waitFor({ state: "hidden" });

      const messageBox = bar.getByRole(current.role);
      await messageBox.getByText(current.text).waitFor();
      assert.equal(await bar.getByText("Job requested.").count(), 0);
      const jobLink = messageBox.getByRole("link", { name: "View job" });
      assert.equal(await jobLink.getAttribute("href"), `/next/jobs/${current.jobId}`);
      assert.equal(await aadr2m.isDisabled(), true);
    }
  }
);

test(
  "#2201: reference installs started elsewhere or after returning from View job refresh inventory via JobsStore",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.clock.install();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    let aadrState = "missing";
    let targetsState = "missing";
    let jobsPolls = 0;
    const jobList = [];
    const releaseEventStream = Promise.withResolvers();
    t.after(() => releaseEventStream.resolve());

    await page.route("**/api/next/references", (route) =>
      route.fulfill({
        json: {
          status: {
            referenceLibrary: { path: "/fixtures/ref", exists: true },
            referenceGenomeLibrary: { available: true },
            genomes: [],
            annotations: {},
            managedResources: {
              hg38: { "microarray-targets": targetsState },
              hg19: { "microarray-targets": "installed" },
              shared: { aadr: aadrState },
            },
            vepCache: { versions: [] },
          },
          listing: { genomes: [] },
          removalAllowed: false,
          downloadsAvailable: true,
        },
      })
    );
    await page.route(/\/api\/next\/jobs(?:\?.*)?$/, (route) => {
      jobsPolls += 1;
      return route.fulfill({ json: { jobs: jobList } });
    });
    await page.route("**/api/next/jobs/aadr-return-job*", (route) => {
      const current = jobList.find((item) => item.id === "aadr-return-job");
      return route.fulfill({
        json: current ?? {
          id: "aadr-return-job",
          op: "data/get",
          lane: "download",
          status: "running",
          created: "2026-01-01",
        },
      });
    });
    await page.route("**/api/next/references/download", (route) => {
      const payload = route.request().postDataJSON();
      if (payload.approval) {
        jobList.push({
          id: "aadr-return-job",
          op: "data/get",
          lane: "download",
          status: "running",
          created: "2026-01-01",
        });
        return route.fulfill({ json: { job: { id: "aadr-return-job" } } });
      }
      return route.fulfill({
        json: {
          consent: {
            mode: "low",
            approval: "aadr-return-ticket",
            origins: ["https://dataverse.harvard.edu"],
            folders: ["/fixtures/library/aadr"],
            files: ["v66.p1_2m.snp"],
            downloadBytes: 135_000_000,
          },
        },
      });
    });
    await page.route("**/v1/jobs/aadr-return-job/events", async (route) => {
      await releaseEventStream.promise;
      await route.abort();
    });
    await page.route("**/v1/ops/microarray/make", (route) =>
      route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "microarray/make",
          params: { properties: {} },
        },
      })
    );
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json:
          targetsState === "installed"
            ? { ready: true, diagnostics: [] }
            : {
                ready: false,
                diagnostics: [{ code: "microarray_targets_missing", message: "Missing microarray targets." }],
              },
      })
    );

    await page.goto(`${url}/next/task/microarray`);
    await page.getByRole("textbox", { name: "Made from" }).fill("/data/shared-jobs.vcf.gz");
    const aadr2m = page.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    const missingTargets = page.getByRole("status").filter({ hasText: /Microarray target data is missing/ });
    const run = page.getByRole("button", { name: "Make the files" });
    await missingTargets.waitFor();
    assert.equal(await aadr2m.isDisabled(), true);
    await page.getByText("Missing microarray targets.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(await run.isDisabled(), true);

    // Start AADR install, follow "View job", and return before it finishes.
    await page.getByRole("button", { name: "Install AADR SNP panels…" }).click();
    const dialog = page.getByRole("dialog", { name: "Download AADR v66.p1 SNP panels (HO, 1240K, 2M)?" });
    await dialog.getByRole("button", { name: "Allow and download" }).click();
    await dialog.waitFor({ state: "hidden" });

    const viewJob = page.locator(".aadr-panel-bar").getByRole("link", { name: "View job" });
    await viewJob.click();
    await page.waitForURL(/\/next\/jobs\/aadr-return-job$/);
    await page.goBack();
    await page.waitForURL(/\/next\/task\/microarray$/);

    // Mount-time read still sees AADR missing while the job is running.
    await missingTargets.waitFor();
    assert.equal(await aadr2m.isDisabled(), true);

    // Complete the AADR install; JobsStore observes data/get succeeding and refreshes inventory without reopening.
    jobList[0] = { ...jobList[0], status: "succeeded", finished: "2026-01-01T00:01:00Z" };
    aadrState = "installed";
    await triggerJobsPoll(page, () => jobsPolls);
    await aadr2m.and(page.locator(":enabled")).waitFor({ timeout: 12_000 });
    await page.getByText("AADR SNP panels (HO, 1240K, 2M) are installed.").waitFor();

    // A microarray-targets install started elsewhere finishes in JobsStore, clearing the missing notice and rechecking preflight.
    targetsState = "installed";
    jobList.push({
      id: "targets-install-elsewhere",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:02:00Z",
      finished: "2026-01-01T00:03:00Z",
    });
    await triggerJobsPoll(page, () => jobsPolls);
    await missingTargets.waitFor({ state: "hidden", timeout: 12_000 });
    await run.and(page.locator(":enabled")).waitFor({ timeout: 12_000 });
  }
);

function microarrayReferenceInventory(aadrState) {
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
  "#2201: removing AADR 2M after preflight disables Make the files with the resource error until reinstalled",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.clock.install();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    let aadrState = "installed";
    let jobsPolls = 0;
    const jobList = [];
    const estimates = [];

    await page.route("**/api/next/references", (route) =>
      route.fulfill({ json: microarrayReferenceInventory(aadrState) })
    );
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => {
      jobsPolls += 1;
      return route.fulfill({ json: { jobs: jobList } });
    });
    await page.route("**/v1/ops/microarray/make", (route) =>
      route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "microarray/make",
          params: { properties: {} },
        },
      })
    );
    await page.route("**/v1/estimate", (route) => {
      const body = route.request().postDataJSON();
      estimates.push({ aadrState, formats: body?.params?.formats });
      return route.fulfill({ json: { ready: true, diagnostics: [] } });
    });

    await page.goto(`${url}/next/task/microarray`);
    const aadr2m = page.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.and(page.locator(":enabled")).waitFor();
    await page.getByRole("textbox", { name: "Made from" }).fill("/data/aadr-uninstall.vcf.gz");
    await page.getByRole("button", { name: "Select none" }).click();
    await page.getByRole("checkbox", { name: "23andMe · v5", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.check();

    const run = page.getByRole("button", { name: "Make the files" });
    await run.and(page.locator(":enabled")).waitFor();
    assert.equal(estimates.at(-1)?.formats, "23andme_v5,aadr_2m");

    // Removing AADR 2M refreshes inventory, disables submission, and surfaces the resource error.
    aadrState = "missing";
    jobList.push({
      id: "aadr-uninstall-1",
      op: "ref/remove",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:01:00Z",
      finished: "2026-01-01T00:01:05Z",
    });
    await triggerJobsPoll(page, () => jobsPolls);
    const formatsError = page.locator("#dna-test-formats-error");
    await formatsError.waitFor({ timeout: 12_000 });
    assert.match(await formatsError.innerText(), /Needs the AADR SNP panels/);
    assert.equal(await aadr2m.isDisabled(), true);
    assert.equal(await aadr2m.isChecked(), false);
    assert.equal(await run.isDisabled(), true);
    assert.equal(estimates.filter((entry) => entry.aadrState === "missing").length, 0);

    // Reinstalling AADR 2M clears the error, runs a fresh preflight, and re-enables Make the files.
    const countBeforeReinstall = estimates.length;
    aadrState = "installed";
    jobList.push({
      id: "aadr-reinstall-2",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:02:00Z",
      finished: "2026-01-01T00:02:05Z",
    });
    await triggerJobsPoll(page, () => jobsPolls);
    await aadr2m.and(page.locator(":enabled")).waitFor({ timeout: 12_000 });
    await formatsError.waitFor({ state: "hidden", timeout: 12_000 });
    await run.and(page.locator(":enabled")).waitFor({ timeout: 12_000 });
    assert.equal(await aadr2m.isChecked(), true);
    assert.ok(estimates.length > countBeforeReinstall);
    assert.equal(estimates.at(-1)?.formats, "23andme_v5,aadr_2m");
  }
);

test(
  "DNA-test can start a new export after a failed manual submission, but not while it is active",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    let release;
    const finish = new Promise((resolve) => {
      release = resolve;
    });
    t.after(() => release());
    let exportedId;
    let perJobStreams = 0;
    await page.route("**/v1/jobs/*/events", (route) => {
      perJobStreams += 1;
      return route.abort();
    });
    await page.route("**/v1/jobs/events", async (route) => {
      await finish;
      await route.fulfill({
        contentType: "text/event-stream",
        body: `event: status\ndata: ${JSON.stringify({ job_id: exportedId, status: "failed" })}\n\n`,
      });
    });

    await page.goto(`${url}/next/task/microarray`);
    const input = page.getByRole("textbox", { name: "Made from" });
    await input.fill("/data/manual.vcf.bgz");
    await page.getByRole("button", { name: "Make the files" }).click();
    const job = page.getByRole("link", { name: "View job" });
    const restart = page.getByRole("button", { name: "Start a new export" });
    await job.waitFor();
    assert.equal(await restart.count(), 0);
    await page.getByRole("link", { name: "Library", exact: true }).click();
    await page.goBack();
    await job.waitFor();
    assert.equal(await input.inputValue(), "/data/manual.vcf.bgz");
    exportedId = (await job.getAttribute("href")).split("/").at(-1);
    release();
    await restart.click();
    assert.equal(perJobStreams, 0, "Microarray exports must use the global stream");
    await page.getByRole("button", { name: "Make the files" }).and(page.locator(":enabled")).waitFor();
  }
);

test(
  "#1992: the DNA-test action stays in view and directs blocked estimates to the local repair",
  { timeout: 30_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.setViewportSize({ width: 1100, height: 620 });
    const input = "/data/unindexed.bam";
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: {
          ready: false,
          diagnostics: [{ code: "index_missing", message: "No usable index.", repair_op: "reads/index", path: input }],
          disk: [{ paths: [], estimated_bytes: 2000, available_bytes: 9000 }],
        },
      })
    );

    await page.goto(`${url}/next/task/microarray`);
    await page.getByRole("textbox", { name: "Made from" }).fill(input);
    const action = page.getByRole("region", { name: "Output preview" });
    const repair = page.getByRole("list", { name: "Check results" }).getByRole("link", { name: "Open index repair" });
    await repair.waitFor();
    await action.getByText(/9 kB available/).waitFor();
    const run = page.getByRole("button", { name: "Make the files" });
    assert.equal(await run.isDisabled(), true);
    const main = page.getByRole("main");
    await main.evaluate((element) => {
      element.scrollTop = 0;
    });
    const before = await run.boundingBox();
    // Scroll to the end of the guided form; its action remains in reach.
    await main.locator("article.guided").evaluate((element) => element.scrollIntoView({ block: "end" }));
    const after = await run.boundingBox();
    assert.ok(before.y + before.height <= 620 && Math.abs(before.y - after.y) <= 1);
    await repair.press("Enter");
    await page.waitForURL(/\/next\/task\/check\?tool=sort-index&op=reads%2Findex/);
    assert.equal(page.url().includes(input), false);
  }
);

test("#1992: an unconfirmed export only resends the same job ID and settings", { timeout: 30_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
  const page = await openPage(t);
  page.setDefaultTimeout(12_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  const attempts = [];
  await page.route("**/v1/ops/microarray/make", async (route) => {
    if (route.request().method() === "GET")
      return route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op: "microarray/make",
          params: { properties: {} },
        },
      });
    const id = route.request().headers()["x-wgse-job-id"];
    attempts.push({ id, body: route.request().postDataJSON() });
    if (attempts.length === 1) return route.abort();
    await route.fulfill({ status: 202, json: { id } });
  });
  await page.route("**/api/next/jobs/*?connect=1", (route) =>
    route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
  );
  await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
  await page.goto(`${url}/next/task/microarray`);
  await page.getByRole("textbox", { name: "Made from" }).fill("/data/example.vcf");
  await page.getByRole("button", { name: "Make the files" }).click();
  await page.getByRole("button", { name: "Find submitted job" }).click();
  await page.getByRole("button", { name: "Resend export" }).click();
  const link = page.getByRole("link", { name: "View job" });
  await link.waitFor();
  assert.ok(attempts[0].id);
  assert.equal(await link.getAttribute("href"), `/next/jobs/${attempts[0].id.slice(0, 8)}`);
  assert.deepEqual(attempts, [attempts[0], attempts[0]]);
});

test(
  "#2238: removing AADR 2M after an uncertain export blocks Resend export with the readiness prompt until reinstalled",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.clock.install();
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    let aadrState = "installed";
    let jobsPolls = 0;
    const jobList = [];
    const attempts = [];
    const estimates = [];

    await page.route("**/api/next/references", (route) =>
      route.fulfill({ json: microarrayReferenceInventory(aadrState) })
    );
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => {
      jobsPolls += 1;
      return route.fulfill({ json: { jobs: jobList } });
    });
    await page.route("**/api/next/jobs/*?connect=1", (route) =>
      route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
    );
    await page.route("**/v1/ops/microarray/make", async (route) => {
      if (route.request().method() === "GET")
        return route.fulfill({
          json: {
            kind: "job",
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op: "microarray/make",
            params: { properties: {} },
          },
        });
      const id = route.request().headers()["x-wgse-job-id"];
      attempts.push({ id, body: route.request().postDataJSON() });
      if (attempts.length === 1) return route.abort();
      await route.fulfill({ status: 202, json: { id } });
    });
    await page.route("**/v1/estimate", (route) => {
      const body = route.request().postDataJSON();
      estimates.push({ aadrState, formats: body?.params?.formats });
      return route.fulfill({ json: { ready: true, diagnostics: [] } });
    });

    await page.goto(`${url}/next/task/microarray`);
    const aadr2m = page.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.and(page.locator(":enabled")).waitFor();
    const sourceInput = page.getByRole("textbox", { name: "Made from" });
    await sourceInput.fill("/data/aadr-uncertain.vcf.gz");
    await page.getByRole("button", { name: "Select none" }).click();
    await page.getByRole("checkbox", { name: "23andMe · v5", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.check();

    const makeFiles = page.getByRole("button", { name: "Make the files" });
    await makeFiles.and(page.locator(":enabled")).click();
    const findJob = page.getByRole("button", { name: "Find submitted job" });
    await findJob.waitFor();
    assert.equal(attempts.length, 1);
    assert.equal(attempts[0].body.formats, "23andme_v5,aadr_2m");

    // Remove AADR 2M, then look up the uncertain job and receive unknown_job.
    aadrState = "missing";
    jobList.push({
      id: "aadr-delete-2238",
      op: "ref/remove",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:01:00Z",
      finished: "2026-01-01T00:01:05Z",
    });
    await triggerJobsPoll(page, () => jobsPolls);
    await page.getByText(/AADR formats \(HO, 1240K, 2M\) are unavailable until/).waitFor();
    await findJob.click();

    const resend = page.getByRole("button", { name: "Resend export" });
    await resend.waitFor();
    const formatsError = page.locator("#dna-test-formats-error");
    await formatsError.waitFor();
    assert.match(await formatsError.innerText(), /Needs the AADR SNP panels/);
    assert.equal(await resend.isDisabled(), true);
    assert.equal(await findJob.isVisible(), true);
    assert.equal(await findJob.isDisabled(), false);
    assert.equal(await page.getByRole("button", { name: "Install AADR SNP panels…" }).isDisabled(), false);
    assert.equal(await page.getByRole("checkbox", { name: "23andMe · v5", exact: true }).isDisabled(), true); // locator-guard: dynamic — runtime DNA-test format label
    assert.equal(await sourceInput.inputValue(), "/data/aadr-uncertain.vcf.gz");
    assert.equal(attempts.length, 1);
    assert.equal(estimates.filter((entry) => entry.aadrState === "missing").length, 0);

    // Reinstalling AADR 2M clears the readiness error and allows resending the same job ID and settings.
    aadrState = "installed";
    jobList.push({
      id: "aadr-reinstall-2238",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:02:00Z",
      finished: "2026-01-01T00:02:05Z",
    });
    await triggerJobsPoll(page, () => jobsPolls);
    await formatsError.waitFor({ state: "hidden" });
    await resend.and(page.locator(":enabled")).waitFor();

    // Even if AADR 2M is removed silently right before clicking Resend export, the click-time check blocks it.
    aadrState = "missing";
    await resend.click();
    await formatsError.waitFor();
    assert.equal(await resend.isDisabled(), true);
    assert.equal(attempts.length, 1);

    // Restore AADR 2M and resend the saved request with the original job ID and settings.
    aadrState = "installed";
    jobList.push({
      id: "aadr-reinstall-2238-b",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:03:00Z",
      finished: "2026-01-01T00:03:05Z",
    });
    await triggerJobsPoll(page, () => jobsPolls);
    await formatsError.waitFor({ state: "hidden" });
    await resend.and(page.locator(":enabled")).click();
    const link = page.getByRole("link", { name: "View job" });
    await link.waitFor();
    assert.equal(await link.getAttribute("href"), `/next/jobs/${attempts[0].id.slice(0, 8)}`);
    assert.deepEqual(attempts, [attempts[0], attempts[0]]);
  }
);

test(
  "#2238: switching source during Resend export refresh aborts resending the previous source and keeps its saved attempt",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    let holdNextRefresh = false;
    let refreshStartedResolve;
    const refreshStarted = new Promise((resolve) => {
      refreshStartedResolve = resolve;
    });
    let releaseRefresh;
    let sourceAReady = true;
    const attempts = [];
    const estimates = [];

    await page.route("**/api/next/references", async (route) => {
      if (holdNextRefresh) {
        holdNextRefresh = false;
        refreshStartedResolve();
        await new Promise((resolve) => {
          releaseRefresh = resolve;
        });
      }
      return route.fulfill({ json: microarrayReferenceInventory("installed") });
    });
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/api/next/jobs/*?connect=1", (route) =>
      route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
    );
    await page.route("**/v1/ops/microarray/make", async (route) => {
      if (route.request().method() === "GET")
        return route.fulfill({
          json: {
            kind: "job",
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op: "microarray/make",
            params: { properties: {} },
          },
        });
      const id = route.request().headers()["x-wgse-job-id"];
      attempts.push({ id, body: route.request().postDataJSON() });
      if (attempts.length === 1) return route.abort();
      await route.fulfill({ status: 202, json: { id } });
    });
    await page.route("**/v1/estimate", (route) => {
      const body = route.request().postDataJSON();
      const input = body?.params?.input;
      const ready = input === "/data/source-a.vcf.gz" ? sourceAReady : true;
      estimates.push({ input, ready });
      return route.fulfill({
        json: {
          ready,
          diagnostics: ready ? [] : [{ severity: "error", message: "Source A is missing" }],
        },
      });
    });

    await page.goto(`${url}/next/task/microarray`);
    const sourceInput = page.getByRole("textbox", { name: "Made from" });
    await sourceInput.fill("/data/source-a.vcf.gz");
    const makeFiles = page.getByRole("button", { name: "Make the files" });
    await makeFiles.and(page.locator(":enabled")).click();
    const findJob = page.getByRole("button", { name: "Find submitted job" });
    await findJob.waitFor();
    await findJob.click();
    const resend = page.getByRole("button", { name: "Resend export" });
    await resend.and(page.locator(":enabled")).waitFor();
    assert.equal(attempts.length, 1);

    // Make source A unready while source B stays ready, then hold the refresh started by Resend export.
    sourceAReady = false;
    holdNextRefresh = true;
    const refreshDone = page.waitForResponse("**/api/next/references");
    await resend.click();
    await refreshStarted;
    assert.equal(await resend.isDisabled(), true);

    // Switch to valid source B before resources.refresh() resolves.
    await sourceInput.fill("/data/source-b.vcf.gz");
    releaseRefresh();
    await refreshDone;
    await makeFiles.and(page.locator(":enabled")).waitFor();
    assert.equal(attempts.length, 1);

    // Switching back to source A still has its saved resend attempt and checks A's own readiness.
    await sourceInput.fill("/data/source-a.vcf.gz");
    await resend.waitFor();
    await page.getByText("Source A is missing").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(await resend.isDisabled(), true);
    assert.equal(attempts.length, 1);
    assert.equal(
      estimates.some((entry) => entry.input === "/data/source-a.vcf.gz" && entry.ready === false),
      true
    );
  }
);

test(
  "#2238: overlapping microarray inventory refresh blocks Resend export until in-flight and queued reads finish",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.clock.install();
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    let aadrState = "installed";
    let jobsPolls = 0;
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
        const staleState = aadrState;
        slowReadStartedResolve();
        await new Promise((resolve) => {
          releaseSlowRead = resolve;
        });
        return route.fulfill({ json: microarrayReferenceInventory(staleState) });
      }
      return route.fulfill({ json: microarrayReferenceInventory(aadrState) });
    });
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => {
      jobsPolls += 1;
      return route.fulfill({ json: { jobs: jobList } });
    });
    await page.route("**/api/next/jobs/*?connect=1", (route) =>
      route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
    );
    await page.route("**/v1/ops/microarray/make", async (route) => {
      if (route.request().method() === "GET")
        return route.fulfill({
          json: {
            kind: "job",
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op: "microarray/make",
            params: { properties: {} },
          },
        });
      const id = route.request().headers()["x-wgse-job-id"];
      attempts.push({ id, body: route.request().postDataJSON() });
      if (attempts.length === 1) return route.abort();
      await route.fulfill({ status: 202, json: { id } });
    });
    await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));

    await page.goto(`${url}/next/task/microarray`);
    const aadr2m = page.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.and(page.locator(":enabled")).waitFor();
    await page.getByRole("textbox", { name: "Made from" }).fill("/data/aadr-overlap.vcf.gz");
    await page.getByRole("button", { name: "Select none" }).click();
    await page.getByRole("checkbox", { name: "23andMe · v5", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.check();

    await page.getByRole("button", { name: "Make the files" }).and(page.locator(":enabled")).click();
    const findJob = page.getByRole("button", { name: "Find submitted job" });
    await findJob.waitFor();
    await findJob.click();
    const resend = page.getByRole("button", { name: "Resend export" });
    await resend.and(page.locator(":enabled")).waitFor();
    assert.equal(attempts.length, 1);

    // Start a slow background read that will return stale "installed", then remove AADR 2M before clicking Resend.
    holdSlowRead = true;
    jobList.push({
      id: "aadr-bg-refresh-2238",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:01:00Z",
      finished: "2026-01-01T00:01:05Z",
    });
    await triggerJobsPoll(page, () => jobsPolls);
    await slowReadStarted;
    aadrState = "missing";
    const countAtClick = referencesCount;
    await resend.click();
    assert.equal(attempts.length, 1);

    // Releasing the slow stale read must still await the queued read that reports AADR 2M missing.
    releaseSlowRead();
    const formatsError = page.locator("#dna-test-formats-error");
    await formatsError.waitFor();
    assert.match(await formatsError.innerText(), /Needs the AADR SNP panels/);
    assert.equal(await resend.isDisabled(), true);
    assert.equal(attempts.length, 1);
    assert.ok(referencesCount >= countAtClick + 1);
  }
);

test(
  "#2238: failed microarray inventory refresh after AADR 2M removal blocks Resend export with a retry action",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-speed", "10", "--mock-guided"]);
    const page = await openPage(t);
    await page.clock.install();
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    let aadrState = "installed";
    let failReferences = false;
    let jobsPolls = 0;
    const jobList = [];
    const attempts = [];
    const estimates = [];

    await page.route("**/api/next/references", (route) => {
      if (failReferences) return route.fulfill({ status: 503, json: { error: "inventory unavailable" } });
      return route.fulfill({ json: microarrayReferenceInventory(aadrState) });
    });
    await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => {
      jobsPolls += 1;
      return route.fulfill({ json: { jobs: jobList } });
    });
    await page.route("**/api/next/jobs/*?connect=1", (route) =>
      route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
    );
    await page.route("**/v1/ops/microarray/make", async (route) => {
      if (route.request().method() === "GET")
        return route.fulfill({
          json: {
            kind: "job",
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op: "microarray/make",
            params: { properties: {} },
          },
        });
      const id = route.request().headers()["x-wgse-job-id"];
      attempts.push({ id, body: route.request().postDataJSON() });
      if (attempts.length === 1) return route.abort();
      await route.fulfill({ status: 202, json: { id } });
    });
    await page.route("**/v1/estimate", (route) => {
      estimates.push(route.request().postDataJSON()?.params?.formats);
      return route.fulfill({ json: { ready: true, diagnostics: [] } });
    });

    await page.goto(`${url}/next/task/microarray`);
    const aadr2m = page.getByRole("checkbox", { name: "AADR · 2M", exact: true }); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.and(page.locator(":enabled")).waitFor();
    const sourceInput = page.getByRole("textbox", { name: "Made from" });
    await sourceInput.fill("/data/aadr-refresh-fail.vcf.gz");
    await page.getByRole("button", { name: "Select none" }).click();
    await page.getByRole("checkbox", { name: "23andMe · v5", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
    await aadr2m.check();

    await page.getByRole("button", { name: "Make the files" }).and(page.locator(":enabled")).click();
    const findJob = page.getByRole("button", { name: "Find submitted job" });
    await findJob.waitFor();
    await findJob.click();
    const resend = page.getByRole("button", { name: "Resend export" });
    await resend.and(page.locator(":enabled")).waitFor();
    assert.equal(attempts.length, 1);

    // Panel is removed and the inventory read fails; Resend export must block with a retry action even though /v1/estimate passes.
    aadrState = "missing";
    failReferences = true;
    const estimatesBeforeClick = estimates.length;
    await resend.click();

    const formatsError = page.locator("#dna-test-formats-error");
    await formatsError.waitFor();
    assert.match(await formatsError.innerText(), /Couldn’t check installed data\. Try again\./);
    assert.equal(await resend.isDisabled(), true);
    assert.equal(await findJob.isVisible(), true);
    assert.equal(await findJob.isDisabled(), false);
    assert.equal(await page.getByRole("checkbox", { name: "23andMe · v5", exact: true }).isDisabled(), true); // locator-guard: dynamic — runtime DNA-test format label
    assert.equal(await sourceInput.inputValue(), "/data/aadr-refresh-fail.vcf.gz");
    assert.equal(attempts.length, 1);
    assert.equal(estimates.length, estimatesBeforeClick);

    const formats = page.getByRole("group", { name: "Which formats do you need?" });
    const retry = formats.getByRole("button", { name: "Try again", exact: true });
    await retry.and(page.locator(":enabled")).waitFor();
    // #2907 C10: failed inventory has no panel link, so keep the toolbar's route available.
    assert.equal(
      await formats.locator(".matrix-toolbar").getByRole("link", { name: "Reference data", exact: true }).count(),
      1
    );
    assert.equal(
      await formats.locator(".aadr-panel-bar").getByRole("link", { name: "Reference data", exact: true }).count(),
      0
    );

    // Retrying once inventory is reachable reveals the removed panel and keeps Resend blocked.
    failReferences = false;
    await retry.click();
    await formats.getByRole("button", { name: "Install AADR SNP panels…" }).and(page.locator(":enabled")).waitFor();
    assert.match(await formatsError.innerText(), /Needs the AADR SNP panels/);
    assert.equal(await retry.count(), 0);
    assert.equal(await resend.isDisabled(), true);
    assert.equal(attempts.length, 1);

    // Restoring AADR 2M clears the readiness block and resends the original saved job ID and settings.
    aadrState = "installed";
    jobList.push({
      id: "aadr-reinstall-after-fail-2238",
      op: "data/get",
      lane: "download",
      status: "succeeded",
      created: "2026-01-01T00:02:00Z",
      finished: "2026-01-01T00:02:05Z",
    });
    await triggerJobsPoll(page, () => jobsPolls);
    await formatsError.waitFor({ state: "hidden" });
    await resend.and(page.locator(":enabled")).click();
    const link = page.getByRole("link", { name: "View job" });
    await link.waitFor();
    assert.equal(await link.getAttribute("href"), `/next/jobs/${attempts[0].id.slice(0, 8)}`);
    assert.deepEqual(attempts, [attempts[0], attempts[0]]);
  }
);
