import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { configureOfflineVerification } from "./offline-verification-settings.mjs";
import { defaultDesktopAssetArgs, ensureWgsextractd, startWgsextractd } from "./wgsextractd-bin.mjs";

/** Reproduce the review regression with the real wgsextractd app, NDJSON stream and a real, bounded Node job. */
export async function verifyViewerJobs(browser, fixtures, output) {
  const daemonBin = ensureWgsextractd();
  const { appSupportDir, settingsFile } = await configureOfflineVerification(output);
  const root = path.join(output, "job-fixture");
  await mkdir(path.join(root, "Assets"), { recursive: true });
  await writeFile(path.join(root, "Assets/icon.png"), Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=", "base64"));
  const manifest = {
    id: "wgs-extract", displayName: "Viewer job regression",
    pages: [{
      id: "main", title: "Main", sections: [{
        id: "job", actions: [{
          id: "wait", title: "Start job",
          command: { executable: process.execPath, arguments: ["-e", "let n=0; const timer=setInterval(()=>{ console.log('viewer-job-tick'); if(++n===50) clearInterval(timer); },100)"] },
        }],
      }],
    }],
  };
  await writeFile(path.join(root, "manifest.json"), JSON.stringify(manifest));
  await writeFile(path.join(root, "state.json"), JSON.stringify({ uiMode: "advanced" }));

  const daemon = await startWgsextractd({
    binary: daemonBin,
    apiToken: "viewer-job-test-token-0123456789abcdef",
    args: [
      "--host", "127.0.0.1",
      "--port", "0",
      "--bundle", root,
      "--workspace-dir", root,
      "--app-support-dir", appSupportDir,
      "--app-settings-file", settingsFile,
      "--native-jobs",
      "--native-library",
      "--viewer-files",
      ...defaultDesktopAssetArgs(),
    ],
  });
  const context = await browser.newContext({ viewport: { width: 1440, height: 1100 } });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => { if (message.type() === "error") errors.push(message.text()); });
  let completionTimer;
  try {
    const url = `${daemon.url}/classic/`;
    await page.goto(url);
    const completion = Promise.race([
      page.waitForResponse(response => new URL(response.url()).pathname === "/api/run/stream"
        && response.request().postDataJSON()?.action?.actionID === "wait", { timeout: 15_000 }).then(response => response.text()),
      new Promise((_, reject) => { completionTimer = setTimeout(() => reject(new Error("Job terminal stream timed out")), 15_000); }),
    ]);
    void completion.catch(() => {});
    await page.locator('[data-action-id="wait"]').click();
    await page.waitForFunction(() => document.querySelector(".terminal-log")?.textContent?.includes("viewer-job-tick"));
    await page.getByRole("button", { name: "Genome viewer", exact: true }).click();
    const frame = page.frameLocator(".genome-viewer-shell iframe");
    await frame.getByRole("heading", { name: "Genome viewer", exact: true }).waitFor();
    assert.equal(page.url(), url, "Opening the viewer must not navigate away from the action stream.");
    await frame.locator('[name="reference"]').setInputFiles(["reference.fa.gz", "reference.fa.gz.fai", "reference.fa.gz.gzi"].map((name) => path.join(fixtures, name)));
    await frame.locator('[name="tracks"]').setInputFiles(["reads.bam", "reads.bam.bai", "variants.vcf.gz", "variants.vcf.gz.tbi"].map((name) => path.join(fixtures, name)));
    await frame.locator('[data-files] [name="locus"]').fill("chr20:10001200-10001450");
    await frame.getByRole("button", { name: "Open local files", exact: true }).click();
    await frame.locator("[data-viewer-status]").filter({ hasText: "Local tracks loaded" }).waitFor();
    await page.waitForFunction(() => document.querySelector(".terminal-status")?.textContent?.toLowerCase().includes("completed") || document.querySelector('[data-action-id="wait"]')?.disabled === false, { timeout: 15_000 });
    await frame.locator("[data-viewer-status]").filter({ hasText: "Local tracks loaded" }).waitFor();
    assert.equal(await frame.locator('[name="tracks"]').evaluate((input) => input.files.length), 4, "Job-completion renders must not reload the viewer frame.");
    await page.screenshot({ path: path.join(output, "viewer-in-app.png"), fullPage: true });
    await page.getByRole("button", { name: "Back to WGS Extract", exact: true }).click();
    await page.locator('[data-action-id="wait"]').waitFor();
    assert.equal(await page.locator(".genome-viewer-shell").count(), 0, "Returning closes the selected files.");
    await page.waitForFunction(() => (document.querySelector(".terminal-log")?.textContent?.match(/viewer-job-tick/g) ?? []).length >= 50);
    const terminalEvents = (await completion).trim().split("\n").filter(Boolean).map(line => JSON.parse(line))
      .filter(event => ["complete", "cancelled", "error"].includes(event.type));
    assert.equal(terminalEvents.length, 1, "The matching job stream must have one terminal result.");
    const terminal = terminalEvents[0];
    const cancelled = terminal.type === "cancelled";
    assert.equal(terminal.type, "complete", "The job terminal result must complete normally.");
    const exitCode = terminal.result?.exitCode;
    assert.equal(exitCode, 0, "The job must report success, not only its final output tick.");
    assert.deepEqual(errors, [], "Read actual browser console errors from the in-app flow.");
    await writeFile(path.join(output, "viewer-job-proof.json"), JSON.stringify({ exitCode, cancelled, ticks: 50, errors }, null, 2));
  } catch (error) {
    await page.screenshot({ path: path.join(output, "viewer-job-failure.png"), fullPage: true });
    await writeFile(path.join(output, "viewer-job-errors.json"), JSON.stringify(errors, null, 2));
    throw error;
  } finally {
    clearTimeout(completionTimer);
    await context.close();
    await daemon.close();
  }
}
