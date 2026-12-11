import assert from "node:assert/strict";
import test from "node:test";
import { jobHref } from "../src/jobs/format.ts";
import { taskHref, tasksHref, toolTaskHref } from "../src/tasks/routes.ts";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const vcfLibrary = {
  people: [
    {
      id: "fixture",
      name: "Fixture",
      files: [{ id: "calls", tag: "VCF", name: "sample.vcf.gz", location: "/allowed/sample.vcf.gz", status: "ready" }],
    },
  ],
  unassigned: [],
};

const fixtureToolHref = (tool) => toolTaskHref(tool, { person: "fixture", file: "calls" });

const unrelatedBlocker = {
  code: "variant_header_unreadable",
  field: "input",
  severity: "error",
  message: "The VCF or BCF header could not be read.",
};

async function routePgsMissing(page, op, extraDiagnostics = () => []) {
  await page.route("**/v1/library*", (route) => route.fulfill({ json: vcfLibrary }));
  await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [op] } }));
  await page.route("**/v1/ops/health/pgs", (route) => route.fulfill({ json: op }));
  await page.route("**/v1/system", (route) => route.fulfill({ json: { logical_cpus: 4 } }));
  await page.route("**/v1/estimate*", (route) =>
    route.fulfill({
      json: {
        ready: false,
        diagnostics: [
          {
            code: "analysis_data_missing",
            field: "input",
            severity: "error",
            message: "Missing local analysis data: PGS Catalog metadata PGS000297.",
            download: { kind: "analysis", id: "health/pgs", label: "Polygenic score data" },
          },
          ...extraDiagnostics(),
        ],
        steps: [],
        uncertainty: [],
      },
    })
  );
}

test(
  "#2202: annotation tool shows disclosure on missing data, decline sends nothing, accept downloads and enables Start",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1440, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const op = {
      op: "annotate/clinvar",
      kind: "job",
      params: {
        properties: {
          vcf_input: { type: "string", format: "path" },
          clinvar_file: { type: "string", format: "path" },
        },
        required: ["vcf_input"],
      },
    };
    let installed = false;
    let mode = "full";
    const downloadCalls = [];
    const approvedCalls = [];

    await page.route("**/v1/library*", (route) => route.fulfill({ json: vcfLibrary }));
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [op] } }));
    await page.route("**/v1/ops/annotate/clinvar", (route) => route.fulfill({ json: op }));
    await page.route("**/v1/system", (route) => route.fulfill({ json: { logical_cpus: 4 } }));
    await page.route("**/v1/estimate*", (route) =>
      route.fulfill({
        json: installed
          ? { ready: true, diagnostics: [], steps: [], uncertainty: [] }
          : {
              ready: false,
              diagnostics: [
                {
                  code: "analysis_data_missing",
                  field: "vcf_input",
                  severity: "error",
                  message: "Missing local analysis data: NCBI ClinVar.",
                  download: { kind: "resource", id: "clinvar", label: "NCBI ClinVar" },
                },
                unrelatedBlocker,
              ],
              steps: [],
              uncertainty: [],
            },
      })
    );
    await page.route("**/api/next/references/download", async (route) => {
      const body = route.request().postDataJSON();
      downloadCalls.push(body);
      if (body.approval) {
        approvedCalls.push(body);
        installed = true;
        await route.fulfill({ json: { job: { id: "clinvar-dl-1" } } });
        return;
      }
      await route.fulfill({
        json: {
          consent: {
            mode,
            approval: mode === "blocked" ? undefined : "clinvar-ticket-1",
            origins: ["https://ftp.ncbi.nlm.nih.gov"],
            folders: ["/fixtures/references/downloads"],
            files: ["clinvar_hg38.vcf.gz", "clinvar_hg19.vcf.gz"],
            downloadBytes: 403_173_321,
            licences: ["NCBI molecular data: unrestricted redistribution"],
          },
        },
      });
    });
    await page.route("**/api/next/jobs/clinvar-dl-1*", (route) =>
      route.fulfill({ json: { id: "clinvar-dl-1", op: "ref/clinvar", status: "succeeded", created: "2026-01-01" } })
    );

    await page.goto(`${url}${fixtureToolHref("clinvar")}`);
    const actions = page.getByRole("region", { name: "Tool actions" });
    const review = actions.getByRole("button", { name: "Review download…" });
    await review.waitFor();
    assert.equal(await review.isEnabled(), true, "An unrelated blocker must not prevent a resource-only install");
    const startButton = actions.getByRole("button", { name: "Annotate with ClinVar" });
    assert.equal(await startButton.isDisabled(), true);
    assert.equal(downloadCalls.length, 0, "Never downloads or reviews on page load");

    // Open disclosure and decline: nothing sent.
    await review.click();
    const dialog = page.getByRole("dialog", { name: "Download NCBI ClinVar?" });
    await dialog.getByText("https://ftp.ncbi.nlm.nih.gov", { exact: true }).waitFor(); // locator-guard: dynamic — mocked consent origin
    await dialog.getByText("/fixtures/references/downloads", { exact: true }).waitFor(); // locator-guard: dynamic — mocked consent folder
    await dialog.getByText("NCBI molecular data: unrestricted redistribution", { exact: true }).waitFor(); // locator-guard: dynamic — mocked licence notice
    await dialog.getByText(/403/).waitFor();
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await dialog.waitFor({ state: "hidden" });
    assert.equal(approvedCalls.length, 0);
    assert.equal(await startButton.isDisabled(), true);

    // Offline mode blocks accept and links to Network settings.
    mode = "blocked";
    await review.click();
    await dialog.getByRole("link", { name: "Open Settings" }).waitFor();
    assert.equal(await dialog.getByRole("button", { name: "Allow and download" }).count(), 0);
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await dialog.waitFor({ state: "hidden" });

    // Accept downloads ClinVar, rechecks preflight, and enables Start.
    mode = "full";
    await review.click();
    await dialog.getByRole("button", { name: "Allow and download" }).click();
    await dialog.waitFor({ state: "hidden" });
    assert.equal(approvedCalls.length, 1);
    assert.equal(approvedCalls[0].approval, "clinvar-ticket-1");
    await page.waitForFunction(() => {
      const buttons = [...document.querySelectorAll("button")];
      const start = buttons.find((b) => b.textContent?.trim() === "Annotate with ClinVar");
      return Boolean(start && !start.disabled);
    });
  }
);

test(
  "#2177 and #2463: first PGS run offers download and run only after unrelated errors clear",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1440, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const op = {
      op: "health/pgs",
      kind: "job",
      params: {
        properties: {
          input: { type: "string", format: "path" },
          build: { type: "string", enum: ["GRCh37", "GRCh38"] },
          trait: { type: "string" },
          pgs_id: { type: "string" },
          pgs_ids: { type: "array", items: { type: "string" } },
          scoring_file: { type: "string", format: "path" },
          network: { type: "string", enum: ["off", "low", "full"] },
          download: { type: "boolean" },
        },
        required: ["input", "build"],
      },
    };
    let mode = "full";
    const downloadCalls = [];
    const approvedCalls = [];

    let inputBlocked = true;
    await routePgsMissing(page, op, () => (inputBlocked ? [unrelatedBlocker] : []));
    await page.route("**/api/next/references/download", async (route) => {
      const body = route.request().postDataJSON();
      downloadCalls.push(body);
      if (body.approval) {
        approvedCalls.push({ body, origin: route.request().headers()["x-wgse-origin"] });
        await route.fulfill({ json: { job: { id: "pgs-first-run-1" } } });
        return;
      }
      await route.fulfill({
        json: {
          consent: {
            mode,
            approval: mode === "blocked" ? undefined : "pgs-ticket-1",
            origins: ["https://www.pgscatalog.org", "https://ftp.ebi.ac.uk"],
            folders: ["/allowed/pgs_catalog"],
            files: ["PGS000297.json", "PGS000297_GRCh37.txt.gz"],
            downloadBytes: null,
            licences: ["PGS obtained from the Catalog should be cited appropriately"],
          },
        },
      });
    });
    await page.route("**/api/next/jobs/pgs-first-run-1*", (route) =>
      route.fulfill({
        json: {
          id: "pgs-first-run-1",
          op: "health/pgs",
          status: "succeeded",
          created: "2026-01-01",
          finished: "2026-01-01",
          result: { status: "ok", metrics: {} },
        },
      })
    );

    await page.goto(`${url}${fixtureToolHref("pgs")}`);
    await page.getByLabel("Trait", { exact: true }).selectOption("height"); // locator-guard: dynamic — field label supplied by the PGS recipe
    await page.getByText("GRCh37", { exact: true }).click();

    const actions = page.getByRole("region", { name: "Tool actions" });
    const review = actions.getByRole("button", { name: "Review download and run…" });
    await review.waitFor();
    assert.equal(await review.isDisabled(), true);
    assert.equal(downloadCalls.length, 0, "Never downloads on page load");
    inputBlocked = false;
    await actions.getByRole("button", { name: "Recheck" }).click();

    // Decline sends nothing.
    await review.click();
    const dialog = page.getByRole("dialog", { name: "Review download and run" });
    await dialog.getByText("https://www.pgscatalog.org", { exact: true }).waitFor(); // locator-guard: dynamic — mocked consent origin
    await dialog.getByText("https://ftp.ebi.ac.uk", { exact: true }).waitFor(); // locator-guard: dynamic — mocked consent origin
    await dialog.getByText("/allowed/pgs_catalog", { exact: true }).waitFor(); // locator-guard: dynamic — mocked consent folder
    await dialog.getByText("PGS obtained from the Catalog should be cited appropriately", { exact: true }).waitFor(); // locator-guard: dynamic — mocked licence notice
    await dialog.getByText("Public files (2)").click();
    await dialog.getByText("PGS000297.json", { exact: true }).waitFor(); // locator-guard: dynamic — mocked consent file
    assert.equal(downloadCalls[0].kind, "analysis");
    assert.equal(downloadCalls[0].id, "health/pgs");
    assert.equal(downloadCalls[0].options.network, undefined);
    assert.equal(downloadCalls[0].options.download, undefined);
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    assert.equal(approvedCalls.length, 0);

    // Offline mode refuses and points to Network settings.
    mode = "blocked";
    await review.click();
    const settingsLink = dialog.getByRole("link", { name: "Open Settings" });
    await settingsLink.waitFor();
    assert.equal(await settingsLink.getAttribute("href"), "/next/settings/network");
    assert.equal(await dialog.getByRole("button", { name: "Allow download and run" }).count(), 0);
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await dialog.waitFor({ state: "hidden" });

    // Accept starts the first PGS run directly without a failed job first.
    mode = "full";
    await review.click();
    await dialog.getByRole("button", { name: "Allow download and run" }).click();
    await dialog.waitFor({ state: "hidden" });
    assert.equal(approvedCalls.length, 1);
    assert.equal(approvedCalls[0].body.approval, "pgs-ticket-1");
    assert.ok(approvedCalls[0].origin, "Origin header is forwarded for consented analysis run");
    await actions.getByRole("link", { name: "View result" }).waitFor();
  }
);

test(
  "#2202: lineage Y-DNA and microarray tools offer consent-gated download prompts",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1440, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const ops = {
      "lineage/y": {
        op: "lineage/y",
        kind: "job",
        params: { properties: { input: { type: "string", format: "path" }, tree: { type: "string" } } },
      },
      microarray: {
        op: "microarray",
        kind: "job",
        params: { properties: { input: { type: "string", format: "path" }, formats: { type: "string" } } },
      },
    };
    const launches = [];
    await page.route("**/v1/library*", (route) => route.fulfill({ json: vcfLibrary }));
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: Object.values(ops) } }));
    await page.route("**/v1/ops/**", (route) => {
      const key = route.request().url().split("/v1/ops/")[1];
      return route.fulfill({ json: ops[key] });
    });
    await page.route("**/v1/system", (route) => route.fulfill({ json: { logical_cpus: 4 } }));
    await page.route("**/v1/estimate*", (route) => {
      const { op } = route.request().postDataJSON();
      return route.fulfill({
        json: {
          ready: false,
          diagnostics: [
            {
              code: "analysis_data_missing",
              field: "input",
              severity: "error",
              message: `Missing local analysis data for ${op}.`,
              download: { kind: "analysis", id: op, label: op },
            },
          ],
          steps: [],
          uncertainty: [],
        },
      });
    });
    await page.route("**/api/next/references/download", async (route) => {
      const body = route.request().postDataJSON();
      if (body.approval) {
        launches.push(body);
        await route.fulfill({ json: { job: { id: `job-${body.id.replace("/", "-")}` } } });
        return;
      }
      await route.fulfill({
        json: {
          consent: {
            mode: "low",
            approval: `ticket-${body.id}`,
            origins:
              body.id === "microarray"
                ? ["https://hgdownload.soe.ucsc.edu"]
                : ["https://github.com", "https://release-assets.githubusercontent.com"],
            folders: ["/fixtures/references"],
            files: body.id === "microarray" ? ["hg38ToHg19.over.chain.gz"] : ["yfull-tree-14.06.0.tar.gz"],
            downloadBytes: 25_000_000,
            licences:
              body.id === "microarray"
                ? ["UCSC Chain Files: free for non-commercial use"]
                : ["CC-BY-4.0 tree; CC-BY-SA YBrowse positions"],
          },
        },
      });
    });
    await page.route("**/api/next/jobs/job-*", (route) => {
      const id = route.request().url().split("/api/next/jobs/")[1].split("?")[0];
      const op = id.includes("microarray") ? "microarray" : "lineage/y";
      return route.fulfill({ json: { id, op, status: "succeeded", created: "2026-01-01", finished: "2026-01-01" } });
    });

    for (const [slug, opId, host, licence] of [
      ["y-haplogroup", "lineage/y", "https://github.com", "CC-BY-4.0 tree; CC-BY-SA YBrowse positions"],
      ["microarray", "microarray", "https://hgdownload.soe.ucsc.edu", "UCSC Chain Files: free for non-commercial use"],
    ]) {
      await page.goto(`${url}${fixtureToolHref(slug)}`);
      const actions = page.getByRole("region", { name: "Tool actions" });
      await actions.getByRole("button", { name: "Review download and run…" }).click();
      const dialog = page.getByRole("dialog", { name: "Review download and run" });
      await dialog.getByText(host, { exact: true }).waitFor();
      await dialog.getByText(licence, { exact: true }).waitFor();
      await dialog.getByRole("button", { name: "Allow download and run" }).click();
      await dialog.waitFor({ state: "hidden" });
      await actions.getByRole("link", { name: "View result" }).waitFor();
      assert.equal(launches.at(-1).id, opId);
    }
    assert.equal(launches.length, 2);
  }
);

test(
  "#2224: uncertain download approval retains approval UUID and blocks new submissions until recovery confirms",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1440, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const op = {
      op: "health/pgs",
      kind: "job",
      params: {
        properties: {
          input: { type: "string", format: "path" },
          build: { type: "string", enum: ["GRCh37", "GRCh38"] },
          trait: { type: "string" },
        },
        required: ["input", "build"],
      },
    };
    let reviewCount = 0;
    const approvedIds = [];
    const lookupModes = new Map([
      ["pgs-uncertain-1", ["outage", "missing"]],
      ["pgs-uncertain-2", ["found"]],
    ]);

    await routePgsMissing(page, op);
    await page.route("**/api/next/references/download", async (route) => {
      const body = route.request().postDataJSON();
      if (body.approval) {
        approvedIds.push(body.approval);
        await route.fulfill({ json: { uncertain: true } });
        return;
      }
      reviewCount += 1;
      await route.fulfill({
        json: {
          consent: {
            mode: "full",
            approval: `pgs-uncertain-${reviewCount}`,
            origins: ["https://www.pgscatalog.org"],
            folders: ["/allowed/pgs_catalog"],
            files: ["PGS000297.json"],
            downloadBytes: null,
            licences: ["PGS obtained from the Catalog should be cited appropriately"],
          },
        },
      });
    });
    await page.route("**/api/next/jobs/pgs-uncertain-*", async (route) => {
      const id = route.request().url().split("/api/next/jobs/")[1].split("?")[0];
      const queue = lookupModes.get(id) ?? [];
      const next = queue.length > 1 ? queue.shift() : queue[0];
      if (next === "outage") {
        await route.fulfill({ status: 503, json: { error: { code: "busy", message: "Busy" } } });
        return;
      }
      if (next === "missing") {
        await route.fulfill({ status: 404, json: { error: { code: "unknown_job", message: "Not found" } } });
        return;
      }
      await route.fulfill({
        json: {
          id,
          op: "health/pgs",
          status: "succeeded",
          created: "2026-01-01",
          finished: "2026-01-01",
          result: { status: "ok", metrics: {} },
        },
      });
    });

    await page.goto(`${url}${fixtureToolHref("pgs")}`);
    await page.getByLabel("Trait", { exact: true }).selectOption("height"); // locator-guard: dynamic — field label supplied by the PGS recipe
    await page.getByText("GRCh37", { exact: true }).click();

    const actions = page.getByRole("region", { name: "Tool actions" });
    const review = actions.getByRole("button", { name: "Review download and run…" });
    await review.click();
    const dialog = page.getByRole("dialog", { name: "Review download and run" });
    await dialog.getByRole("button", { name: "Allow download and run" }).click();
    await dialog.waitFor({ state: "hidden" });

    // Uncertain approval blocks new review/submissions and exposes recovery.
    const findJob = actions.getByRole("button", { name: "Find submitted job" });
    await findJob.waitFor();
    assert.equal(await review.count(), 0);
    assert.equal(await actions.getByRole("button", { name: "Recheck" }).isDisabled(), true);

    // Transient 503 during recovery keeps new submissions blocked.
    await findJob.click();
    await actions.getByRole("alert").waitFor();
    assert.equal(await findJob.isVisible(), true);
    assert.equal(await review.count(), 0);

    // Definite 404 unknown_job unlocks review so a new attempt can proceed.
    await findJob.click();
    await review.waitFor();
    assert.deepEqual(approvedIds, ["pgs-uncertain-1"]);

    // Second uncertain approval: recovery finds the job by its approval UUID and attaches to it.
    await review.click();
    await dialog.getByRole("button", { name: "Allow download and run" }).click();
    await dialog.waitFor({ state: "hidden" });
    await findJob.waitFor();
    assert.equal(await review.count(), 0);
    await findJob.click();
    await actions.getByRole("link", { name: "View result" }).waitFor();
    assert.deepEqual(approvedIds, ["pgs-uncertain-1", "pgs-uncertain-2"]);
  }
);

test(
  "#2224: returning during an approved download POST offers recovery for its UUID",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1440, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await routePgsMissing(page, {
      op: "health/pgs",
      kind: "job",
      params: {
        properties: {
          input: { type: "string", format: "path" },
          build: { type: "string", enum: ["GRCh37", "GRCh38"] },
          trait: { type: "string" },
        },
        required: ["input", "build"],
      },
    });
    const id = "7e80215c-ff08-47dd-8bb8-80cb36413d8a";
    const posted = Promise.withResolvers();
    const release = Promise.withResolvers();
    t.after(release.resolve);
    const approvals = [];
    await page.route("**/api/next/references/download", async (route) => {
      const { approval } = route.request().postDataJSON();
      if (approval) {
        approvals.push(approval);
        posted.resolve();
        await release.promise;
        await route.fulfill({ json: { job: { id } } });
        return;
      }
      await route.fulfill({
        json: {
          consent: {
            mode: "full",
            approval: id,
            origins: ["https://www.pgscatalog.org"],
            folders: ["/allowed/pgs_catalog"],
            files: ["PGS000297.json"],
            downloadBytes: null,
          },
        },
      });
    });
    let admitted = false;
    await page.route(`**/api/next/jobs/${id}*`, (route) =>
      admitted
        ? route.fulfill({
            json: { id, op: "health/pgs", status: "succeeded", created: "2026-01-01", result: { status: "ok" } },
          })
        : route.fulfill({ status: 404, json: { error: { code: "unknown_job", message: "Not found" } } })
    );

    const tool = fixtureToolHref("pgs");
    await page.goto(`${url}${tool}`);
    async function selectRun() {
      await page.getByLabel("Trait", { exact: true }).selectOption("height"); // locator-guard: dynamic — field label supplied by the PGS recipe
      await page.getByText("GRCh37", { exact: true }).click();
    }
    await selectRun();
    const actions = page.getByRole("region", { name: "Tool actions" });
    const review = actions.getByRole("button", { name: "Review download and run…" });
    await review.click();
    const dialog = page.getByRole("dialog", { name: "Review download and run" });
    await dialog.getByRole("button", { name: "Allow download and run" }).click();
    await posted.promise;

    // Navigate within the app while the POST is still waiting for its reply.
    async function navigate(path) {
      await page.evaluate((href) => {
        globalThis.history.pushState(null, "", href);
        globalThis.dispatchEvent(new globalThis.PopStateEvent("popstate"));
      }, path);
    }
    await navigate(tasksHref());
    await actions.waitFor({ state: "detached" });
    await navigate(tool);
    await selectRun();
    const recover = actions.getByRole("button", { name: "Find submitted job" });
    await recover.click();
    await actions.getByRole("alert").filter({ hasText: "Could not confirm the job." }).waitFor();
    assert.equal(await recover.isVisible(), true, "404 cannot rule out the still-running POST");
    assert.equal(await review.count(), 0);

    admitted = true;
    await recover.click();
    await actions.getByRole("link", { name: "View result" }).waitFor();
    const reply = page.waitForResponse((response) => response.url().endsWith("/references/download"));
    release.resolve();
    await reply;
    assert.deepEqual(approvals, [id]);
  }
);

test(
  "#2224: an accepted resource download keeps Recheck disabled until its job finishes",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const page = await (await launchBrowser(t)).newPage({ viewport: { width: 1440, height: 900 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const op = {
      op: "annotate/clinvar",
      kind: "job",
      params: {
        properties: { vcf_input: { type: "string", format: "path" } },
        required: ["vcf_input"],
      },
    };
    let finished = false;

    await page.route("**/v1/library*", (route) => route.fulfill({ json: vcfLibrary }));
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: [op] } }));
    await page.route("**/v1/ops/annotate/clinvar", (route) => route.fulfill({ json: op }));
    await page.route("**/v1/system", (route) => route.fulfill({ json: { logical_cpus: 4 } }));
    await page.route("**/v1/estimate*", (route) =>
      route.fulfill({
        json: finished
          ? { ready: true, diagnostics: [], steps: [], uncertainty: [] }
          : {
              ready: false,
              diagnostics: [
                {
                  code: "analysis_data_missing",
                  field: "vcf_input",
                  severity: "error",
                  message: "Missing local analysis data: NCBI ClinVar.",
                  download: { kind: "resource", id: "clinvar", label: "NCBI ClinVar" },
                },
              ],
              steps: [],
              uncertainty: [],
            },
      })
    );
    await page.route("**/api/next/references/download", async (route) => {
      const body = route.request().postDataJSON();
      if (body.approval) {
        await route.fulfill({ json: { job: { id: "clinvar-slow-1" } } });
        return;
      }
      await route.fulfill({
        json: {
          consent: {
            mode: "full",
            approval: "clinvar-slow-ticket",
            origins: ["https://ftp.ncbi.nlm.nih.gov"],
            folders: ["/fixtures/references/downloads"],
            files: ["clinvar_hg38.vcf.gz"],
            downloadBytes: 403_173_321,
          },
        },
      });
    });
    await page.route("**/api/next/jobs/clinvar-slow-1*", (route) =>
      route.fulfill({
        json: {
          id: "clinvar-slow-1",
          op: "ref/clinvar",
          status: finished ? "succeeded" : "running",
          created: "2026-01-01",
        },
      })
    );

    await page.goto(`${url}${fixtureToolHref("clinvar")}`);
    const actions = page.getByRole("region", { name: "Tool actions" });
    await actions.getByRole("button", { name: "Review download…" }).click();
    const dialog = page.getByRole("dialog", { name: "Download NCBI ClinVar?" });
    await dialog.getByRole("button", { name: "Allow and download" }).click();
    await dialog.waitFor({ state: "hidden" });

    // While the job runs, a recheck would drop the prompt that tracks it.
    await actions.getByRole("link", { name: "View job" }).waitFor();
    assert.equal(await actions.getByRole("button", { name: "Recheck" }).isDisabled(), true);

    finished = true;
    await page.waitForFunction(() => {
      const buttons = [...document.querySelectorAll("button")];
      const start = buttons.find((b) => b.textContent?.trim() === "Annotate with ClinVar");
      return Boolean(start && !start.disabled);
    });
  }
);

test("#2463: DNA-test gates analysis downloads and keeps the review open", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-guided"]);
  const page = await (await launchBrowser(t)).newPage();
  let inputBlocked = true;
  await page.route("**/v1/estimate", (route) =>
    route.fulfill({
      json: {
        ready: false,
        diagnostics: [
          {
            code: "analysis_data_missing",
            field: "input",
            severity: "error",
            message: "Missing local analysis data: microarray templates.",
            download: { kind: "analysis", id: "microarray", label: "Microarray templates" },
          },
          ...(inputBlocked ? [unrelatedBlocker] : []),
        ],
      },
    })
  );
  await page.route("**/api/next/references/download", (route) =>
    route.fulfill({
      json: {
        consent: {
          mode: "full",
          approval: "microarray-ticket",
          origins: ["https://example.com"],
          folders: ["/references/microarray"],
          files: ["template.tsv.gz"],
          downloadBytes: null,
        },
      },
    })
  );

  await page.goto(`${url}${taskHref("microarray")}`);
  await page.getByRole("textbox", { name: "Made from" }).fill("/data/calls.vcf.bgz");
  const review = page.getByRole("button", { name: "Review download and run…" });
  await review.waitFor();
  assert.equal(await review.isDisabled(), true);
  inputBlocked = false;
  await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("wgse:dependency-recheck")));
  await review.click();
  const dialog = page.getByRole("dialog", { name: "Review download and run" });
  await dialog.waitFor();
  await page.evaluate(async () => {
    globalThis.dispatchEvent(new globalThis.Event("wgse:dependency-recheck"));
    await new Promise((resolve) => globalThis.requestAnimationFrame(resolve));
  });
  await dialog.getByRole("button", { name: "Allow download and run" }).waitFor();
  assert.equal(await dialog.isVisible(), true);
});

test(
  "#2463: returning to Guided ancestry recovers the approved run even after preflight clears",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const page = await (await launchBrowser(t)).newPage();
    page.setDefaultTimeout(12_000);
    const id = "7e80215c-ff08-47dd-8bb8-80cb36413d8b";
    const posted = Promise.withResolvers();
    const release = Promise.withResolvers();
    t.after(release.resolve);
    let admitted = false;
    const requests = [];
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        json: {
          ready: admitted,
          diagnostics: admitted
            ? []
            : [
                {
                  code: "analysis_data_missing",
                  severity: "error",
                  message: "Missing local analysis data: ancestry reference.",
                  download: { kind: "analysis", id: "ancestry/admixture", label: "Ancestry reference" },
                },
              ],
        },
      })
    );
    await page.route("**/api/next/references/download", async (route) => {
      const body = route.request().postDataJSON();
      requests.push(body);
      if (body.approval) {
        posted.resolve();
        await release.promise;
        await route.fulfill({ json: { job: { id } } });
        return;
      }
      await route.fulfill({
        json: {
          consent: {
            mode: "full",
            approval: id,
            origins: ["https://example.com"],
            folders: ["/references"],
            files: ["ancestry.npz"],
            downloadBytes: null,
          },
        },
      });
    });
    await page.route(`**/v1/jobs/${id}`, (route) =>
      route.fulfill({ json: { id, op: "ancestry/admixture", status: "running" } })
    );

    const path = taskHref("haplogroups");
    await page.goto(`${url}${path}`);
    const source = page.getByLabel("Made from");
    await source.fill("/data/fixture.txt");
    const start = page.getByRole("button", { name: "Estimate Mixture" });
    await page.getByRole("button", { name: "Review download and run…" }).click();
    await page.getByRole("button", { name: "Allow download and run" }).click();
    await posted.promise;

    async function navigate(href) {
      await page.evaluate((next) => {
        globalThis.history.pushState(null, "", next);
        globalThis.dispatchEvent(new globalThis.PopStateEvent("popstate"));
      }, href);
    }
    await navigate(tasksHref());
    await start.waitFor({ state: "detached" });
    admitted = true;
    const reply = page.waitForResponse((response) => response.url().endsWith("/references/download"));
    release.resolve();
    await reply;
    await navigate(path);
    await source.fill("/data/fixture.txt");
    const recovery = page.getByRole("button", { name: "Find submitted job" });
    await recovery.waitFor();
    assert.equal(await start.isDisabled(), true);
    const lookup = page.waitForRequest(`**/v1/jobs/${id}`);
    await recovery.click();
    await lookup;
    const job = page.getByRole("link", { name: "View job" });
    await job.waitFor();
    assert.equal(await job.getAttribute("href"), jobHref(id));
    assert.deepEqual(
      requests.map(({ approval }) => approval),
      [undefined, id]
    );
    assert.match(requests[0].options.outdir, /\/WGSEv6\/ancestry-[a-f0-9-]+$/);
    assert.equal(requests[1].options.outdir, requests[0].options.outdir);
  }
);
