import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const title = "Eye, hair and skin colour (HIrisPlex-S)";
const op = "extract/hirisplex-s";

test(
  "HIrisPlex-S on a person has one local export action and reloads saved coverage",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, ["--mock-guided"]);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 390, height: 900 } });
    const outbound = [];
    const external = [];
    await page.route(
      (target) => target.origin !== url,
      (route) => {
        outbound.push(route.request().url());
        return route.abort();
      }
    );
    await page.route(`${url}/api/docs/open`, (route) => {
      external.push(route.request().postDataJSON());
      return route.fulfill({ json: { ok: true } });
    });

    const source = "/data/fixture.gvcf.gz";
    const id = randomUUID();
    const created = "2026-01-01T00:00:00Z";
    const summary = { id, op, created, finished: created, status: "succeeded" };
    const file = { id: "trait-input", tag: "gVCF", name: "fixture.gvcf.gz", path: source, status: "ready", size_gb: 1 };
    const person = { id: "traits-fixture", name: "Avery", files: [file] };
    const library = await (await fetch(`${url}/v1/library`)).json();
    await page.route(`${url}/v1/library`, (route) =>
      route.fulfill({ json: { ...library, people: [person], files: [file] } })
    );
    let saved = false;
    await page.route(
      (target) => target.pathname === "/v1/jobs" && target.searchParams.has("source"),
      (route) =>
        route.fulfill({
          json: {
            jobs: saved && new URL(route.request().url()).searchParams.get("source") === source ? [summary] : [],
          },
        })
    );
    await page.route(`${url}/v1/jobs/${id}`, (route) =>
      route.fulfill({
        json: {
          ...summary,
          result: {
            metrics: { called_markers: 39, total_markers: 41 },
            details: { missing_markers: ["rs12203592"], low_coverage_markers: ["rs12913832"] },
            outputs: [{ path: "/data/exports/fixture_hirisplex-s.csv", role: "hirisplex_s_csv" }],
          },
        },
      })
    );
    await page.route(`${url}/v1/jobs/${id}/events`, (route) =>
      route.fulfill({
        contentType: "text/event-stream",
        body: 'event: status\ndata: {"status":"succeeded"}\n\n',
      })
    );

    const estimates = [];
    await page.route(`${url}/v1/estimate`, (route) => {
      const body = route.request().postDataJSON();
      if (body.op !== op) return route.continue();
      estimates.push(body.params);
      return route.fulfill({ json: { ready: true, diagnostics: [] } });
    });
    const submissions = [];
    await page.route(`${url}/v1/ops/${op}`, (route) => {
      if (route.request().method() !== "POST") return route.continue();
      submissions.push(route.request().postDataJSON());
      saved = true;
      return route.fulfill({ status: 202, json: { id, op, status: "running", created } });
    });

    await page.goto(`${url}/next/people/${slugFor(person.id)}`);
    await page.getByRole("link", { name: title, exact: true }).click();
    await page.getByRole("heading", { name: title, exact: true }).waitFor();
    const sourceCard = page.getByRole("region", { name: "Source file", exact: true });
    await sourceCard.getByText(file.name, { exact: true }).waitFor(); // locator-guard: dynamic — mock fixture filename
    await sourceCard.getByText(/MIN_DP/).waitFor();
    await page.getByText(/upload the CSV yourself/).waitFor();
    await page.getByText(/predictions, not diagnoses/).waitFor();
    const main = page.getByRole("main");
    const create = main.getByRole("button", { name: "Create CSV", exact: true });
    const options = main.getByText("All options", { exact: true });
    await create.click({ trial: true });
    await assertMainFits(page);
    await options.click();
    assert.equal(await main.getByRole("region", { name: "Source file", exact: true }).count(), 1);
    assert.equal(await create.count(), 1);
    await main.getByRole("textbox", { name: "Output folder" }).fill("/data/exports");
    await main.getByRole("combobox", { name: "Genome Build" }).selectOption("GRCh38");
    await main.getByRole("spinbutton", { name: "Minimum reads per marker" }).fill("12");
    await assertMainFits(page);
    await create.click();

    const payload = { input: source, network: "off", outdir: "/data/exports", build: "GRCh38", min_dp: 12 };
    assert.deepEqual(submissions, [payload]);
    assert.deepEqual(estimates.at(-1), payload);
    const result = main.getByRole("region", { name: "Saved HIrisPlex-S export" });
    await result.getByText("Called: 39 of 41", { exact: true }).waitFor(); // locator-guard: dynamic — measured fixture coverage
    await result.getByText("Missing or unusable: 1", { exact: true }).waitFor(); // locator-guard: dynamic — measured fixture coverage
    await result.getByText("Low coverage: 1", { exact: true }).waitFor(); // locator-guard: dynamic — measured fixture coverage
    await result.getByText("rs12203592", { exact: true }).waitFor(); // locator-guard: dynamic — marker from result
    await result.getByText("rs12913832", { exact: true }).waitFor(); // locator-guard: dynamic — marker from result
    await page.reload();
    await result.getByRole("link", { name: "View saved result" }).waitFor();
    await result.getByText("fixture_hirisplex-s.csv", { exact: true }).waitFor(); // locator-guard: dynamic — generated filename
    assert.deepEqual(external, []);
    assert.deepEqual(outbound, []);

    // Preview has no desktop credential; add one only to exercise the installed click handler.
    await page.evaluate(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-loopback-token";
    });
    const opened = page.waitForResponse(`${url}/api/docs/open`);
    await page.getByRole("button", { name: "Open Erasmus MC calculator" }).click();
    await opened;
    assert.deepEqual(external, [{ url: "https://hirisplex.erasmusmc.nl/" }]);
    assert.deepEqual(outbound, []);
  }
);
