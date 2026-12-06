import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const shotsDir = fileURLToPath(new URL("../../../out/2178/", import.meta.url));
const phoneViewport = { width: 390, height: 844 };

test(
  "#2178: paired phone opens HTML report, offers View for images/text, downloads VCF, and stays local-log safe at mobile viewport",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: phoneViewport, colorScheme: "light", locale: "en-US" });
    const context = page.context();
    const phoneToken = `${"p".repeat(32)}.${"s".repeat(43)}`;
    const htmlId = "a".repeat(43);
    const pngId = "b".repeat(43);
    const txtId = "c".repeat(43);
    const vcfId = "d".repeat(43);
    let permissions = { viewResults: true, downloadResults: true };
    let expired = false;

    const job = {
      id: "phone-qc",
      op: "vcf/call",
      status: "succeeded",
      created: "2026-12-06",
      result: {
        outputs: [
          { path: "/allowed/qc-report.html" },
          { path: "/allowed/coverage-plot.png" },
          { path: "/allowed/summary.txt" },
          { path: "/allowed/sample-variants-hg38.vcf.gz" },
        ],
      },
    };

    await page.addInitScript((token) => {
      globalThis.__WGSE_PHONE_TOKEN__ = token;
    }, phoneToken);

    await page.route("**/api/next/settings", (route) => {
      assert.equal(route.request().headers()["x-wgse-phone-token"], phoneToken);
      assert.equal(route.request().headers()["x-gfc-token"], undefined);
      return route.fulfill({
        json: {
          path: "",
          target: "",
          values: { keep_awake: false },
          workspace: "",
          bundleWorkspace: "",
          remote: true,
          phoneSession: {
            paired: true,
            label: "Alex's phone",
            permissions,
          },
          ui: "next",
          network: { consent: "deferred", mode: "off", detectedCost: "unknown", allowUpdateChecks: false },
        },
      });
    });

    await page.route("**/api/next/library", (route) => {
      assert.equal(route.request().headers()["x-wgse-phone-token"], phoneToken);
      return route.fulfill({
        json: {
          people: [],
          unassigned: [
            { id: "e".repeat(64), name: "sample-variants-hg38.vcf.gz", kind: "VCF", size_bytes: 512, status: "ready" },
          ],
        },
      });
    });
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [job] } }));
    await page.route("**/api/next/jobs/phone-qc?connect=1", (route) => route.fulfill({ json: job }));
    await page.route("**/api/next/jobs/phone-qc/outputs", (route) =>
      route.fulfill({
        json: {
          files: [
            {
              name: "qc-report.html",
              receipt: htmlId,
              state: "available",
              viewable: permissions.viewResults,
              size_bytes: 240,
            },
            {
              name: "coverage-plot.png",
              receipt: pngId,
              state: "available",
              viewable: permissions.viewResults,
              size_bytes: 1800,
            },
            {
              name: "summary.txt",
              receipt: txtId,
              state: "available",
              viewable: permissions.viewResults,
              size_bytes: 90,
            },
            {
              name: "sample-variants-hg38.vcf.gz",
              receipt: vcfId,
              state: "available",
              viewable: false,
              size_bytes: 4096,
            },
          ],
        },
      })
    );

    await context.route("**/api/next/files/jobs/phone-qc/**", (route) => {
      if (route.request().method() === "POST") {
        assert.equal(route.request().headers()["x-wgse-phone-token"], phoneToken);
        assert.equal(route.request().headers()["x-gfc-token"], undefined);
        if (expired) {
          return route.fulfill({ status: 401, json: { error: "Expired", code: "phone_session_expired" } });
        }
        return route.fulfill({ json: { ok: true } });
      }
      if (route.request().url().endsWith("/view")) {
        return route.fulfill({
          contentType: "text/html; charset=utf-8",
          headers: { "content-security-policy": "sandbox; default-src 'none'; script-src 'none'" },
          body: '<h1>Phone QC Report</h1><script>document.body.dataset.scriptRan = "yes"</script>',
        });
      }
      return route.fulfill({
        contentType: "application/octet-stream",
        headers: { "content-disposition": 'attachment; filename="sample-variants-hg38.vcf.gz"' },
        body: "VCF-BYTES",
      });
    });

    await mkdir(shotsDir, { recursive: true });
    await page.goto(`${url}/next/#jobs/phone-qc`);

    const filesRegion = page.getByRole("region", { name: "Files made" });
    const viewHtml = filesRegion.getByRole("button", { name: "View: qc-report.html" });
    await viewHtml.waitFor();
    await filesRegion.getByRole("button", { name: "View: coverage-plot.png" }).waitFor();
    await filesRegion.getByRole("button", { name: "View: summary.txt" }).waitFor();
    const downloadVcf = filesRegion.getByRole("button", { name: "Download: sample-variants-hg38.vcf.gz" });
    await downloadVcf.waitFor();

    // Native actions and job logs must stay unavailable on paired phones.
    assert.equal(await filesRegion.getByRole("button", { name: "Show in folder", exact: true }).count(), 0);
    assert.equal(await filesRegion.getByRole("button", { name: /^Open:/ }).count(), 0);
    await page.getByText("Log", { exact: true }).click();
    await page.getByText(/Job logs can contain private paths/).waitFor();
    assert.equal(await page.getByRole("link", { name: "Download full log" }).count(), 0);
    await assertMainFits(page);
    await page.screenshot({ path: `${shotsDir}phone-job-result.png`, fullPage: true });

    // Open HTML report in a sandboxed browser tab.
    const popup = page.waitForEvent("popup");
    await viewHtml.click();
    const reportTab = await popup;
    await reportTab.getByRole("heading", { name: "Phone QC Report" }).waitFor();
    assert.equal(await reportTab.locator("body").getAttribute("data-script-ran"), null);
    await reportTab.close();

    // Download VCF file.
    const download = page.waitForEvent("download");
    await downloadVcf.click();
    assert.equal((await download).suggestedFilename(), "sample-variants-hg38.vcf.gz");

    // Phone status page reflects paired session instead of "Not available yet".
    await page.goto(`${url}/next/#phone`);
    await page.getByText("Connected as a paired phone").waitFor();
    await page.getByText(/Paired as Alex's phone\./).waitFor();
    await assertMainFits(page);

    // View-only pairing hides Download buttons while keeping View for reports/images/text.
    permissions = { viewResults: true, downloadResults: false };
    await page.goto(`${url}/next/#jobs/phone-qc`);
    await page.reload();
    await viewHtml.waitFor();
    assert.equal(await downloadVcf.count(), 0);
    assert.equal(await filesRegion.getByRole("button", { name: /^Download/ }).count(), 0);

    // Expired pairing refuses opening and announces re-pairing guidance.
    expired = true;
    await viewHtml.click();
    await filesRegion
      .getByRole("alert")
      .getByText(/This phone session expired or was removed/)
      .waitFor();
  }
);
