import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { randomBytes } from "node:crypto";
import { once } from "node:events";
import { mkdir, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import test, { after } from "node:test";
import { fileURLToPath } from "node:url";
import { loadCatalogues } from "../scripts/locale-catalogues.mjs";
import { assertMainFits, launchBrowser, slugFor, waitForLayoutSettled } from "./browser.mjs";
import { choosePersonAction } from "./person-menu.mjs";
import { startPreview } from "./preview.mjs";

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

const personId = "a".repeat(32);
const cramId = "1".repeat(64);
const bamId = "2".repeat(64);
const vcfId = "3".repeat(64);
const genVcfId = "4".repeat(64);
const pairAR1Id = "5".repeat(64);
const pairAR2Id = "6".repeat(64);
const pairBR1Id = "7".repeat(64);
const pairBR2Id = "8".repeat(64);
const singleFqId = "9".repeat(64);
const orphanR2Id = "c".repeat(64);
const plainVcfId = "a".repeat(64);
const copyVcfId = "b".repeat(64);
const personRoute = `/next/people/alice-sample-${slugFor(personId)}`;

function createMetadataState({
  destructiveAllowed = true,
  extraFiles = [],
  cramPrimary = true,
  bamOverrides = {},
  catalogUnreadable = false,
} = {}) {
  let generation = 1;
  const version = () => generation.toString(16).padStart(64, "0");
  const people = [
    {
      id: personId,
      name: "Alice Sample",
      note: "Initial note",
      relationship: "Self",
      first_tested: "2020",
      ...(catalogUnreadable ? { catalog_unreadable: true } : {}),
      files: [
        {
          id: cramId,
          name: "alice.cram",
          kind: "CRAM",
          size_bytes: 2_000_000_000,
          status: "ready",
          location: "/data/Alice/alice.cram",
          origin: "lab",
          ...(cramPrimary ? { primary: true } : {}),
        },
        {
          id: bamId,
          name: "alice_realigned.bam",
          kind: "BAM",
          size_bytes: 1_500_000_000,
          status: "ready",
          location: "/data/Alice/alice_realigned.bam",
          origin: "lab",
          ...bamOverrides,
        },
        {
          id: vcfId,
          name: "alice_calls.vcf.gz",
          kind: "VCF",
          size_bytes: 40_000_000,
          status: "ready",
          location: "/data/Alice/alice_calls.vcf.gz",
          origin: "lab",
        },
        {
          id: genVcfId,
          name: "alice_VarQC.vcf.gz",
          kind: "VCF",
          size_bytes: 12_000_000,
          status: "ready",
          location: "/data/Alice/wgse/alice_VarQC.vcf.gz",
          origin: "generated",
        },
        ...extraFiles,
      ],
    },
  ];
  return {
    destructiveAllowed,
    people,
    unassigned: [],
    unlisted: [],
    requests: [],
    version,
    bumpVersion: () => {
      generation++;
    },
  };
}

let sharedBackendPromise = null;
let sharedPreviewPromise = null;
let activeState = createMetadataState();
const fileCleanups = [];
const fileAbort = new AbortController();

after(async () => {
  fileAbort.abort();
  while (fileCleanups.length > 0) {
    await fileCleanups.pop()();
  }
});

const fileLifecycle = {
  signal: fileAbort.signal,
  after(fn) {
    fileCleanups.push(fn);
  },
};

function getSharedBackend() {
  if (!sharedBackendPromise) {
    sharedBackendPromise = (async () => {
      const token = randomBytes(16).toString("hex");
      const password = randomBytes(32).toString("hex");
      const slotFor = (file) => {
        if (file.kind === "BAM" || file.kind === "CRAM") return "alignment";
        if (file.kind === "VCF" || file.kind === "gVCF") return "vcf";
        return /_R2\./i.test(file.name) ? "fastq_r2" : "fastq_r1";
      };

      const fake = createServer(async (request, response) => {
        if (request.headers.authorization !== `Bearer ${token}`) {
          response.writeHead(401).end();
          return;
        }
        const state = activeState;
        const pathOnly = request.url?.split("?")[0] ?? "";
        if (request.method === "GET" && (pathOnly === "/v1/" || pathOnly === "/v1")) {
          response
            .writeHead(200, { "Content-Type": "application/json" })
            .end(JSON.stringify({ name: "wgsextract", version: "0.0.0-test" }));
          return;
        }
        if (request.method === "GET" && pathOnly === "/v1/library") {
          const includeUnlisted = request.url === "/v1/library?include_unlisted=1";
          response.writeHead(200, { "Content-Type": "application/json" }).end(
            JSON.stringify({
              people: state.people,
              unassigned: state.unassigned,
              unlisted: includeUnlisted ? state.unlisted : [],
              truncated: false,
              version: state.version(),
            })
          );
          return;
        }
        if (request.method === "GET" && pathOnly === "/v1/disks") {
          response.writeHead(200, { "Content-Type": "application/json" }).end(
            JSON.stringify({
              disks: [
                {
                  id: "d".repeat(64),
                  name: "Fixture disk",
                  free_bytes: 5e9,
                  total_bytes: 10e9,
                  reserved_bytes: 0,
                  known_reserved_bytes: 0,
                  unestimated_jobs: 0,
                },
              ],
            })
          );
          return;
        }
        if (request.method === "GET" && pathOnly === "/v1/jobs") {
          response.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({ jobs: [] }));
          return;
        }
        if (request.method === "GET" && pathOnly === `/v1/library/people/${personId}/removable-outputs`) {
          const person = state.people[0];
          if (!person) {
            response.writeHead(404).end();
            return;
          }
          const outputs = person.files
            .filter((f) => f.origin === "generated")
            .map((f) => ({
              id: f.id,
              name: f.name,
              path: f.location,
              size_bytes: f.size_bytes,
              indexes: f.id === genVcfId ? [`${f.location}.tbi`] : [],
            }));
          response.writeHead(200, { "Content-Type": "application/json" }).end(
            JSON.stringify({
              version: state.version(),
              destructive_allowed: state.destructiveAllowed,
              files: outputs,
            })
          );
          return;
        }
        if (request.method === "POST") {
          let raw = "";
          for await (const chunk of request) raw += chunk;
          const data = JSON.parse(raw);
          state.requests.push({ url: pathOnly, data });
          if (data.version !== state.version()) {
            response
              .writeHead(409, { "Content-Type": "application/json" })
              .end(JSON.stringify({ error: { code: "library_changed", message: "Changed" } }));
            return;
          }
          state.bumpVersion();
          const person = state.people[0];
          if (pathOnly === `/v1/library/people/${personId}`) {
            person.name = data.name;
            person.note = data.note;
            person.relationship = data.relationship;
            person.first_tested = data.first_tested || undefined;
            response
              .writeHead(200, { "Content-Type": "application/json" })
              .end(JSON.stringify({ version: state.version() }));
            return;
          }
          if (pathOnly === `/v1/library/people/${personId}/primary`) {
            const chosen = person.files.find((f) => f.id === data.file_id);
            const slot = slotFor(chosen);
            const mate = data.mate_file_id ? person.files.find((f) => f.id === data.mate_file_id) : undefined;
            const slots = new Set([slot]);
            if (mate) slots.add(slotFor(mate));
            else if (slot === "fastq_r1") slots.add("fastq_r2");
            for (const f of person.files) {
              if (slots.has(slotFor(f))) delete f.primary;
            }
            chosen.primary = true;
            if (mate) mate.primary = true;
            response
              .writeHead(200, { "Content-Type": "application/json" })
              .end(JSON.stringify({ version: state.version() }));
            return;
          }
          if (pathOnly === "/v1/library/files/origin") {
            for (const f of person.files) {
              if (data.file_ids.includes(f.id)) f.origin = data.origin;
            }
            response
              .writeHead(200, { "Content-Type": "application/json" })
              .end(JSON.stringify({ version: state.version() }));
            return;
          }
          if (pathOnly === "/v1/library/files/visibility" && data.confirmed === true) {
            const ids = new Set(data.file_ids);
            if (!data.listed) {
              const kept = [];
              for (const f of person.files) {
                if (ids.has(f.id)) state.unlisted.push(f);
                else kept.push(f);
              }
              person.files = kept;
            }
            response
              .writeHead(200, { "Content-Type": "application/json" })
              .end(JSON.stringify({ version: state.version() }));
            return;
          }
          if (pathOnly === `/v1/library/people/${personId}/remove` && data.confirmed === true) {
            const removed = state.people.pop();
            let deleted;
            if (data.delete_outputs) {
              const delIds = new Set(data.delete_file_ids ?? []);
              deleted = [];
              for (const f of removed.files) {
                if (delIds.has(f.id)) {
                  deleted.push(f.location);
                  if (f.id === genVcfId) deleted.push(`${f.location}.tbi`);
                } else {
                  state.unassigned.push(f);
                }
              }
            } else {
              state.unassigned.push(...removed.files);
            }
            response
              .writeHead(200, { "Content-Type": "application/json" })
              .end(JSON.stringify({ version: state.version(), ...(deleted ? { deleted } : {}) }));
            return;
          }
        }
        response.writeHead(404).end();
      });

      const privateDir = fileURLToPath(
        new URL(`../../../out/2199/library-meta-test-${randomBytes(6).toString("hex")}`, import.meta.url)
      );
      await mkdir(privateDir, { recursive: true, mode: 0o700 });
      fileLifecycle.after(() => rm(privateDir, { recursive: true, force: true }));

      fake.listen(0, "127.0.0.1");
      await once(fake, "listening");
      fileLifecycle.after(
        () =>
          new Promise((resolve) => {
            fake.closeAllConnections?.();
            fake.close(() => resolve());
          })
      );

      const discovery = `${privateDir}/server.json`;
      const review = `${privateDir}/review.txt`;
      await writeFile(
        discovery,
        JSON.stringify({ url: `http://127.0.0.1:${fake.address().port}/v1`, pid: process.pid, token }),
        { mode: 0o600 }
      );
      await writeFile(review, password, { mode: 0o600 });
      return { discovery, review, password };
    })().catch((error) => {
      sharedBackendPromise = null;
      throw error;
    });
  }
  return sharedBackendPromise;
}

async function getSharedPreviewUrl() {
  if (!sharedPreviewPromise) {
    sharedPreviewPromise = (async () => {
      const { discovery } = await getSharedBackend();
      return await startPreview(fileLifecycle, ["--api", "real", "--server-json", discovery, "--library-edits"]);
    })().catch((error) => {
      sharedPreviewPromise = null;
      throw error;
    });
  }
  return sharedPreviewPromise;
}

async function startMetadataFixture(options = {}) {
  const backend = await getSharedBackend();
  activeState = createMetadataState(options);
  return {
    ...backend,
    people: activeState.people,
    unassigned: activeState.unassigned,
    unlisted: activeState.unlisted,
    requests: activeState.requests,
  };
}

test("#3171: a saved edit with a failed refresh offers refresh rather than resubmission", async (t) => {
  const { people } = await startMetadataFixture();
  const [url, browser] = await runConcurrent([getSharedPreviewUrl(), launchBrowser(t)]);
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  let writes = 0;
  await page.route(`**/v1/library/people/${personId}`, async (route) => {
    writes++;
    people[0].first_tested = "2022";
    await route.fulfill({ json: { version: route.request().postDataJSON().version, refresh_required: true } });
  });
  await page.goto(`${url}${personRoute}`);
  await page.getByRole("heading", { name: "Alice Sample" }).waitFor();
  await choosePersonAction(page, "Edit name and details…");
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("First tested").fill("2022");
  await dialog.getByRole("button", { name: "Done" }).click();
  await dialog
    .getByText(
      "Your change was saved, but the library could not be refreshed. Refresh the library; do not submit the change again."
    )
    .waitFor();
  assert.equal(await dialog.getByRole("button", { name: "Done" }).count(), 0);
  await dialog.getByRole("button", { name: "Refresh library" }).click();
  await dialog.waitFor({ state: "hidden" });
  assert.equal(writes, 1);
  await choosePersonAction(page, "Edit name and details…");
  assert.equal(await dialog.getByLabel("First tested").inputValue(), "2022");
});

test("#2785: a failed Library editor chunk preserves layout and focus and the next edit retries", async (t) => {
  await startMetadataFixture();
  const [url, browser] = await runConcurrent([getSharedPreviewUrl(), launchBrowser(t)]);
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const chunk = /\/assets\/LibraryDialog-[^/]+\.js$/;
  const held = Promise.withResolvers();
  const requested = Promise.withResolvers();
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await page.route(
    chunk,
    async (route) => {
      requested.resolve();
      await held.promise;
      await route.abort();
    },
    { times: 1 }
  );
  await page.goto(`${url}${personRoute}`);
  await page.getByRole("heading", { name: "Alice Sample" }).waitFor();
  await waitForLayoutSettled(page);
  const before = await page.locator(".app").boundingBox();
  const pageBefore = await page.locator(".page").boundingBox();
  const opener = page.getByRole("button", { name: "Person settings", exact: true });
  await choosePersonAction(page, "Edit name and details…");
  await requested.promise;
  try {
    await waitForLayoutSettled(page);
    assert.equal(await page.locator(".page > .loading-state, .page > .state-notice").count(), 0);
    assert.deepEqual(await page.locator(".app").boundingBox(), before);
    assert.deepEqual(await page.locator(".page").boundingBox(), pageBefore);
  } finally {
    held.resolve();
  }
  await page.getByRole("status").filter({ hasText: "Couldn’t open the editor. Try again." }).waitFor();
  await waitForLayoutSettled(page);
  assert.equal(await page.getByRole("dialog").count(), 0);
  assert.equal(await page.locator(".page > .loading-state, .page > .state-notice").count(), 0);
  assert.deepEqual(await page.locator(".app").boundingBox(), before);
  assert.equal(await opener.evaluate((element) => element === document.activeElement), true);

  await choosePersonAction(page, "Edit name and details…");
  const dialog = page.getByRole("dialog");
  assert.equal(await dialog.getByLabel("First tested").inputValue(), "2020");
  await dialog.getByRole("button", { name: "Done" }).click();
  await dialog.waitFor({ state: "hidden" });
  assert.deepEqual(pageErrors, []);
});

test(
  "#2199: person metadata (first_tested), primary file selector, origin toggle, batch unlist, and confirmed output deletion",
  { timeout: 60_000 },
  async (t) => {
    const { requests } = await startMetadataFixture({ destructiveAllowed: true });
    const [url, browser] = await runConcurrent([getSharedPreviewUrl(), launchBrowser(t)]);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });

    const editorRequests = [];
    page.on("request", (request) => {
      if (/\/assets\/LibraryDialog-[^/]+\.js$/.test(new URL(request.url()).pathname)) {
        editorRequests.push(request.url());
      }
    });
    await page.goto(`${url}${personRoute}`);
    await page.getByRole("heading", { name: "Alice Sample" }).waitFor();
    assert.deepEqual(editorRequests, [], "#2785: viewing a person must not load the library editor");
    assert.equal(await page.locator(".person-meta-line").count(), 0);
    assert.equal(await page.getByText("First tested 2020", { exact: false }).count(), 0);

    // 1. Edit first_tested metadata in LibraryDialog.
    await choosePersonAction(page, "Edit name and details…");
    const dialog = page.getByRole("dialog");
    assert.equal(await dialog.getByLabel("First tested").inputValue(), "2020");
    assert.ok(editorRequests.length > 0, "#2785: editing loads the library dialog on demand");
    const firstEditorRequests = [...editorRequests];
    await dialog.getByLabel("First tested").fill("2021-06");
    await dialog.getByRole("button", { name: "Done" }).click();
    await dialog.waitFor({ state: "hidden" });
    await choosePersonAction(page, "Edit name and details…");
    assert.equal(await dialog.getByLabel("First tested").inputValue(), "2021-06");
    assert.deepEqual(editorRequests, firstEditorRequests, "#2785: reopening reuses the library dialog");
    await dialog.getByRole("button", { name: "Done" }).click();
    await dialog.waitFor({ state: "hidden" });
    assert.equal(await page.getByText("First tested 2021-06", { exact: false }).count(), 0);

    // 2. Primary/default file selector via row overflow menu.
    const bamRow = page.locator(".source-files > li").filter({ hasText: "alice_realigned.bam" });
    await bamRow.getByLabel("Actions for alice_realigned.bam").click();
    await bamRow.getByRole("button", { name: "Set as default" }).click();
    await page.getByText("Default file updated.").waitFor();
    await bamRow.getByText("Default", { exact: true }).waitFor();

    // 3. Toggle lab vs generated origin via row overflow menu.
    const vcfRow = page.locator(".source-files > li").filter({ hasText: "alice_calls.vcf.gz" });
    await vcfRow.getByLabel("Actions for alice_calls.vcf.gz").click();
    await vcfRow.getByRole("button", { name: "Mark as generated" }).click();
    await page.getByText("Marked as generated output.").waitFor();
    await vcfRow.getByText("Generated", { exact: true }).waitFor();

    // 4. Multi-file selection toolbar: mark back to lab, then batch unlist 2 files.
    await bamRow.getByLabel("Select alice_realigned.bam").check();
    await vcfRow.getByLabel("Select alice_calls.vcf.gz").check();
    await page.getByText("2 selected").waitFor();
    await page.getByRole("button", { name: "Mark as lab original" }).click();
    await page.getByText("Marked 2 files as lab.").waitFor();
    await vcfRow.getByText("Lab original", { exact: true }).waitFor();

    // Select two files and batch-unlist with confirmation.
    await bamRow.getByLabel("Select alice_realigned.bam").check();
    await vcfRow.getByLabel("Select alice_calls.vcf.gz").check();
    await page.getByRole("button", { name: "Remove 2 files from Genome…" }).click();
    const batchDialog = page.getByRole("dialog");
    await batchDialog.getByRole("heading", { name: "Remove 2 files from Genome?" }).waitFor();
    await batchDialog
      .getByText(
        "As a safety precaution so irreplaceable genome and sequencing files are never deleted from disk by mistake, WGS Extract only hides the selected files from this person and your Library and leaves the files on disk untouched. You can restore them later from Unlisted files.",
        { exact: true }
      )
      .waitFor();
    await batchDialog
      .getByText(
        "To delete these files yourself and free disk space, remove them manually in your file manager (Finder, File Explorer, or your system file manager).",
        { exact: true }
      )
      .waitFor();
    await batchDialog.getByRole("button", { name: "Cancel" }).click();
    await page.getByRole("button", { name: "Remove 2 files from Genome…" }).click();
    await batchDialog.getByRole("button", { name: "Remove from Genome" }).click();
    await page.getByText("Removed 2 files from Genome.").waitFor();
    await page.locator(".source-files > li").filter({ hasText: "alice_realigned.bam" }).waitFor({ state: "detached" });
    await page.locator(".source-files > li").filter({ hasText: "alice_calls.vcf.gz" }).waitFor({ state: "detached" });

    // 5. Remove person with separate explicit confirmed deletion of generated outputs.
    await choosePersonAction(page, "Remove from library…");
    const removeDialog = page.getByRole("dialog");
    await removeDialog.getByRole("heading", { name: "Remove this person from the library?" }).waitFor();

    const deleteToggle = removeDialog.getByLabel("Also delete 1 generated output file");
    assert.equal(await deleteToggle.isChecked(), false);
    await deleteToggle.check();

    // Exact file list and index sidecar must be shown before confirming, with one clear confirmation button (no double checkbox).
    await removeDialog.getByText("Files that will be permanently deleted:").waitFor();
    await removeDialog.getByText("/data/Alice/wgse/alice_VarQC.vcf.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    await removeDialog.getByText("Including index: /data/Alice/wgse/alice_VarQC.vcf.gz.tbi", { exact: true }).waitFor();
    await removeDialog.getByText("Lab and original files are never deleted.", { exact: true }).waitFor();

    const submitBtn = removeDialog.getByRole("button", { name: "Remove person and delete outputs" });
    assert.equal(await submitBtn.isDisabled(), false);

    await submitBtn.click();
    await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
    await page.getByText("Removed person and deleted 1 generated file.").waitFor();
    // Lab file remains unassigned and untouched; generated file is gone.
    const unassignedRegion = page.getByRole("region", { name: "Not assigned", exact: true });
    await unassignedRegion.getByText("alice.cram").waitFor(); // locator-guard: dynamic — fixture filename
    await unassignedRegion.getByText("alice_VarQC.vcf.gz").waitFor({ state: "detached" }); // locator-guard: dynamic — fixture filename

    const removeReq = requests.find((r) => r.url === `/v1/library/people/${personId}/remove`);
    assert.deepEqual(removeReq?.data.delete_outputs, true);
    assert.deepEqual(removeReq?.data.delete_file_ids, [genVcfId]);
  }
);

test("a failed person removal lists completed deletions and offers refresh instead of retry", async (t) => {
  await startMetadataFixture();
  const [url, browser, { en }] = await runConcurrent([getSharedPreviewUrl(), launchBrowser(t), loadCatalogues()]);
  const page = await browser.newPage();
  const deleted = ["/data/Alice/wgse/alice_VarQC.vcf.gz"];
  await page.route(`**/v1/library/people/${personId}/remove`, (route) =>
    route.fulfill({ status: 500, json: { error: { code: "internal", message: "Failure", deleted } } })
  );
  await page.goto(`${url}${personRoute}`);
  await choosePersonAction(page, en["next.shell.removePersonFlow"]);
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("checkbox").check();
  await dialog.getByRole("button", { name: en["next.libraryMeta.removeAndDeleteOutputs"] }).click();
  const alert = dialog.getByRole("alert");
  await alert.waitFor();
  assert.deepEqual(await alert.getByRole("listitem").allTextContents(), deleted);
  assert.ok((await alert.innerText()).includes(en["next.libraryMeta.deletedBeforeError"]));
  assert.equal(await dialog.getByRole("checkbox").count(), 0);
  await dialog.getByRole("button", { name: en["next.shell.refreshLibrary"] }).waitFor();
});

test(
  "#2199: person removal disables output deletion when server destructive gate is off and LAN preview blocks new routes",
  { timeout: 60_000 },
  async (t) => {
    const { discovery, review, password } = await startMetadataFixture({
      destructiveAllowed: false,
      catalogUnreadable: true,
    });
    const credentials = { authorization: `Basic ${Buffer.from(`review:${password}`).toString("base64")}` };
    let finishLanChecks;
    const lanChecksDone = new Promise((resolve) => {
      finishLanChecks = resolve;
    });
    await runConcurrent([
      // Read-only LAN preview must block all new library metadata routes before the person is removed.
      (async () => {
        try {
          const lanUrl = await startPreview(
            t,
            ["--api", "real", "--server-json", discovery, "--host", "0.0.0.0", "--review-password-file", review],
            credentials
          );
          await runConcurrent(
            [
              [`library/people/${personId}/removable-outputs`, "GET"],
              [`library/people/${personId}/primary`, "POST"],
              ["library/files/origin", "POST"],
              ["library/files/visibility", "POST"],
            ].map(async ([routePath, method]) => {
              assert.equal((await fetch(`${lanUrl}/v1/${routePath}`, { method, headers: credentials })).status, 404);
            })
          );
          assert.equal(activeState.people.length, 1);
        } finally {
          finishLanChecks();
        }
      })(),
      // Loopback editing with destructive_allowed=false keeps the checkbox disabled and preserves all files.
      (async () => {
        const [url, browser] = await runConcurrent([getSharedPreviewUrl(), launchBrowser(t)]);
        const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
        try {
          await page.goto(`${url}${personRoute}`);
          // A person whose shared genome-config.toml can't be read carries a warning.
          await page.getByText("This person’s genome-config.toml can’t be read.", { exact: false }).waitFor();
          await choosePersonAction(page, "Remove from library…");
          const dialog = page.getByRole("dialog");
          const toggle = dialog.getByLabel("Also delete 1 generated output file");
          assert.equal(await toggle.isDisabled(), true);
          assert.equal(await toggle.isChecked(), false);
          await dialog
            .getByText("Deleting generated outputs is not available in this session", { exact: false })
            .waitFor();
          await lanChecksDone;
          await dialog.getByRole("button", { name: "Remove person", exact: true }).click();
          await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
          const unassignedRegion = page.getByRole("region", { name: "Not assigned", exact: true });
          await unassignedRegion.getByText("alice.cram").waitFor(); // locator-guard: dynamic — fixture filename
          await unassignedRegion.getByText("alice_VarQC.vcf.gz").waitFor(); // locator-guard: dynamic — fixture filename
        } finally {
          await page.close();
        }
      })(),
    ]);
  }
);

test(
  "#2199: paired FASTQ default updates both mates atomically and broken primary BAM does not override usable CRAM in PersonTasks",
  { timeout: 60_000 },
  async (t) => {
    const { requests } = await startMetadataFixture({
      cramPrimary: false,
      bamOverrides: { primary: true, status: "needs_fix", missing_index: true },
      extraFiles: [
        {
          id: pairAR1Id,
          name: "laneA_R1.fastq.gz",
          kind: "FASTQ",
          size_bytes: 500_000_000,
          status: "ready",
          location: "/data/Alice/laneA_R1.fastq.gz",
          origin: "lab",
          primary: true,
        },
        {
          id: pairAR2Id,
          name: "laneA_R2.fastq.gz",
          kind: "FASTQ",
          size_bytes: 500_000_000,
          status: "ready",
          location: "/data/Alice/laneA_R2.fastq.gz",
          origin: "lab",
        },
        {
          id: pairBR1Id,
          name: "laneB_R1.fastq.gz",
          kind: "FASTQ",
          size_bytes: 500_000_000,
          status: "ready",
          location: "/data/Alice/laneB_R1.fastq.gz",
          origin: "lab",
        },
        {
          id: pairBR2Id,
          name: "laneB_R2.fastq.gz",
          kind: "FASTQ",
          size_bytes: 500_000_000,
          status: "ready",
          location: "/data/Alice/laneB_R2.fastq.gz",
          origin: "lab",
        },
        {
          id: singleFqId,
          name: "single.fastq.gz",
          kind: "FASTQ",
          size_bytes: 250_000_000,
          status: "ready",
          location: "/data/Alice/single.fastq.gz",
          origin: "lab",
        },
        {
          id: orphanR2Id,
          name: "orphan_R2.fastq.gz",
          kind: "FASTQ",
          size_bytes: 250_000_000,
          status: "ready",
          location: "/data/Alice/orphan_R2.fastq.gz",
          origin: "lab",
        },
        {
          id: plainVcfId,
          name: "plain_calls.vcf",
          kind: "VCF",
          size_bytes: 30_000_000,
          status: "ready",
          location: "/data/Alice/plain_calls.vcf",
          origin: "lab",
          compressed_copy_id: copyVcfId,
        },
        {
          id: copyVcfId,
          name: "plain_calls.vcf.gz",
          kind: "VCF",
          size_bytes: 10_000_000,
          status: "ready",
          location: "/data/Alice/plain_calls.vcf.gz",
          origin: "generated",
        },
      ],
    });
    const [url, browser] = await runConcurrent([getSharedPreviewUrl(), launchBrowser(t)]);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });

    await page.goto(`${url}${personRoute}`);
    await page.getByRole("heading", { name: "Alice Sample" }).waitFor();

    // PersonTasks must link to the usable CRAM, NOT the broken primary BAM missing its index.
    const taskLinks = await page
      .locator("aside.person-section a[href]")
      .evaluateAll((els) => els.map((el) => el.getAttribute("href") ?? ""));
    assert.ok(
      taskLinks.some((href) => href.includes(slugFor(cramId))),
      `expected usable CRAM link in ${taskLinks.join(", ")}`
    );
    assert.ok(
      taskLinks.every((href) => !href.includes(slugFor(bamId))),
      `broken primary BAM must not appear in PersonTasks links: ${taskLinks.join(", ")}`
    );

    // Pair A has only R1 primary -> menu must still offer "Set as default" to fix the pair.
    const pairARow = page.locator(".source-files > li").filter({ hasText: "laneA_R1/R2.fastq.gz" });
    await pairARow.getByLabel("Actions for laneA_R1/R2.fastq.gz").click();
    await pairARow.getByRole("button", { name: "Set as default" }).waitFor();
    await pairARow.getByLabel("Actions for laneA_R1/R2.fastq.gz").click();

    // Selecting Pair B sends BOTH R1 and R2 atomically.
    const pairBRow = page.locator(".source-files > li").filter({ hasText: "laneB_R1/R2.fastq.gz" });
    await pairBRow.getByLabel("Actions for laneB_R1/R2.fastq.gz").click();
    await pairBRow.getByRole("button", { name: "Set as default" }).click();
    await page.getByText("Default file updated.").waitFor();
    await pairBRow.getByText("Default", { exact: true }).waitFor();
    const pairBReq = requests.find((r) => r.url === `/v1/library/people/${personId}/primary`);
    assert.equal(pairBReq?.data.file_id, pairBR1Id);
    assert.equal(pairBReq?.data.mate_file_id, pairBR2Id);

    // Selecting single-ended FASTQ sends only file_id (no mate_file_id), clearing old R2.
    const singleRow = page.locator(".source-files > li").filter({ hasText: "single.fastq.gz" });
    await singleRow.getByLabel("Actions for single.fastq.gz").click();
    await singleRow.getByRole("button", { name: "Set as default" }).click();
    await singleRow.getByText("Default", { exact: true }).waitFor();
    await pairBRow.getByText("Default", { exact: true }).waitFor({ state: "detached" });
    const singleReq = requests.filter((r) => r.url === `/v1/library/people/${personId}/primary`).at(-1);
    assert.equal(singleReq?.data.file_id, singleFqId);
    assert.equal(singleReq?.data.mate_file_id, undefined);

    // Lone R2 (no active R1 mate) must NOT offer "Set as default" in the overflow menu.
    const orphanRow = page.locator(".source-files > li").filter({ hasText: "orphan_R2.fastq.gz" });
    await orphanRow.getByLabel("Actions for orphan_R2.fastq.gz").click();
    await orphanRow.getByRole("button", { name: "Mark as generated" }).waitFor();
    assert.equal(await orphanRow.getByRole("button", { name: "Set as default" }).count(), 0);
    await orphanRow.getByLabel("Actions for orphan_R2.fastq.gz").click();

    // Compressed-copy VCF row sends ONLY file_id (no mate_file_id) and hides Set as default once primary.
    const copyVcfRow = page.locator(".source-files > li").filter({ hasText: "plain_calls.vcf" });
    await copyVcfRow.getByLabel("Actions for plain_calls.vcf").click();
    await copyVcfRow.getByRole("button", { name: "Set as default" }).click();
    await copyVcfRow.getByText("Default", { exact: true }).waitFor();
    const copyVcfReq = requests.filter((r) => r.url === `/v1/library/people/${personId}/primary`).at(-1);
    assert.equal(copyVcfReq?.data.file_id, plainVcfId);
    assert.equal(copyVcfReq?.data.mate_file_id, undefined);
    await copyVcfRow.getByLabel("Actions for plain_calls.vcf").click();
    await copyVcfRow.getByRole("button", { name: "Mark as generated" }).waitFor();
    assert.equal(await copyVcfRow.getByRole("button", { name: "Set as default" }).count(), 0);
  }
);

test(
  "#2681: Person page FileRow keeps long filenames readable with unified actions across desktop and narrow viewports",
  { timeout: 60_000 },
  async (t) => {
    const rawId = "d".repeat(64);
    const longCramId = "e".repeat(64);
    const rawName = "genome_byron_mcdonald_v5_Full_20241005.zip";
    const cramName = "byron_mcdonald_wgs_30x_hs38DH_realigned_20241010.cram";
    const [url, browser] = await runConcurrent([getSharedPreviewUrl(), launchBrowser(t)]);
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          ui: "next",
          appVersion: "1.0.0",
          setupRevision: 1,
          workspace: "/fixture",
          bundleWorkspace: "/fixture/app",
          path: "/fixture/config.toml",
          target: "/fixture/config.toml",
          remote: false,
          network: { mode: "off", consent: "accepted", allowUpdateChecks: false },
          values: { output_directory: "", temp_directory: "", keep_awake: false },
        },
      })
    );
    await page.route("**/v1/library*", (route) =>
      route.fulfill({
        json: {
          version: "1".padStart(64, "0"),
          truncated: false,
          people: [
            {
              id: personId,
              name: "Alice Sample",
              relationship: "Self",
              files: [
                {
                  id: rawId,
                  name: rawName,
                  kind: "RAW",
                  size_bytes: 5_500_000,
                  status: "ready",
                  location: `/data/byron/microarray/${rawName}`,
                  origin: "lab",
                  build: "GRCh37",
                  kit: "23andMe v5",
                },
                {
                  id: longCramId,
                  name: cramName,
                  kind: "CRAM",
                  size_bytes: 21_400_000_000,
                  status: "ready",
                  location: `/data/byron/wgs/${cramName}`,
                  origin: "lab",
                  primary: true,
                  build: "GRCh38",
                  ref: "hs38DH",
                  depth: 32.4,
                },
              ],
            },
          ],
          unassigned: [],
          unlisted: [],
        },
      })
    );
    await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));

    await page.goto(`${url}${personRoute}`);
    await page.getByRole("heading", { name: "Alice Sample" }).waitFor();

    const rawRow = page.locator(".source-files > li").filter({ hasText: rawName });
    const cramRow = page.locator(".source-files > li").filter({ hasText: cramName });
    await rawRow.getByText("MICROARRAY", { exact: true }).waitFor(); // locator-guard: dynamic — fixture file format tag
    await rawRow.getByText("Lab original", { exact: true }).waitFor();
    await rawRow.getByText("Ready", { exact: true }).waitFor();
    await rawRow.getByRole("button", { name: `Download: ${rawName}`, exact: true }).waitFor();
    await rawRow.getByRole("link", { name: "Estimate Mixture", exact: true }).waitFor();

    for (const viewport of [
      { width: 1280, height: 800 },
      { width: 1440, height: 900 },
      { width: 390, height: 844 },
    ]) {
      await page.setViewportSize(viewport);
      await assertMainFits(page);
      const rawFnBox = await rawRow.locator("bdi.filename").evaluate((el) => {
        const { width, height } = el.getBoundingClientRect();
        return { width, height };
      });
      const cramFnBox = await cramRow.locator("bdi.filename").evaluate((el) => {
        const { width, height } = el.getBoundingClientRect();
        return { width, height };
      });
      assert.ok(
        rawFnBox.width >= 200,
        `Expected ${rawName} width >= 200px at ${viewport.width}x${viewport.height}, got ${rawFnBox.width}px`
      );
      assert.ok(
        rawFnBox.height <= 56,
        `Expected ${rawName} height <= 56px at ${viewport.width}x${viewport.height}, got ${rawFnBox.height}px`
      );
      assert.ok(
        cramFnBox.width >= 200,
        `Expected ${cramName} width >= 200px at ${viewport.width}x${viewport.height}, got ${cramFnBox.width}px`
      );
      assert.ok(
        cramFnBox.height <= 56,
        `Expected ${cramName} height <= 56px at ${viewport.width}x${viewport.height}, got ${cramFnBox.height}px`
      );
    }

    // Every desktop FileRow uses one unified overflow menu rather than duplicate "..." triggers.
    assert.equal(await rawRow.getByLabel(`Actions for ${rawName}`, { exact: true }).count(), 1);
    assert.equal(await cramRow.getByLabel(`Actions for ${cramName}`, { exact: true }).count(), 1);

    // Unified overflow menu exposes both transfer actions and library management actions.
    await page.setViewportSize({ width: 1280, height: 800 });
    await rawRow.getByLabel(`Actions for ${rawName}`, { exact: true }).click();
    await rawRow.getByRole("button", { name: "Show in folder", exact: true }).waitFor();
    await rawRow.getByRole("button", { name: "Mark as generated", exact: true }).waitFor();
    await rawRow.getByRole("button", { name: /^Remove .* from Genome/ }).waitFor();
    await page.keyboard.press("Escape");
  }
);

test(
  "Unlist dialogs never leak local location or fallback path nor render Show in folder on non-loopback LAN or remote sessions",
  { timeout: 60_000 },
  async (t) => {
    const previewUrl = await startPreview(t);
    const browser = await launchBrowser(t);
    const secretLocation = "/secret/Alice/alice.cram";
    const secretFallbackPath = "/secret/Alice/fallback_only.vcf.gz";
    const libraryPayload = {
      version: "lan-privacy-v1",
      people: [
        {
          id: personId,
          name: "Alice Sample",
          files: [
            {
              id: cramId,
              name: "alice.cram",
              kind: "CRAM",
              size_bytes: 2_000_000_000,
              status: "ready",
              location: secretLocation,
              origin: "lab",
            },
            {
              id: vcfId,
              name: "fallback_only.vcf.gz",
              kind: "VCF",
              size_bytes: 40_000_000,
              status: "ready",
              path: secretFallbackPath,
              origin: "lab",
            },
          ],
        },
      ],
      unassigned: [],
      unlisted: [],
    };

    // 1. Non-loopback LAN host (remote: false, localDesktop: false, canEdit: true):
    // Both LibraryDialog (single-file unlist) and BatchUnlistDialog must show safety copy
    // while withholding both `location` and fallback `path` and omitting "Show in folder".
    const lanOrigin = "http://192.168.1.50:8788";
    const lanPage = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    t.after(() => lanPage.close());
    await lanPage.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-lan-privacy";
    });
    await lanPage.route(`${lanOrigin}/**`, async (route) => {
      const parsed = new URL(route.request().url());
      if (parsed.pathname === "/v1/library") {
        return route.fulfill({ json: libraryPayload });
      }
      if (parsed.pathname === "/v1/disks") {
        return route.fulfill({ json: { disks: [] } });
      }
      if (parsed.pathname === "/v1/jobs" || parsed.pathname === "/api/next/jobs") {
        return route.fulfill({ json: { jobs: [] } });
      }
      if (parsed.pathname === "/api/next/settings") {
        return route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } });
      }
      const upstream = await fetch(`${previewUrl}${parsed.pathname}${parsed.search}`);
      const headers = Object.fromEntries(upstream.headers.entries());
      delete headers["content-encoding"];
      delete headers["content-length"];
      const body = Buffer.from(await upstream.arrayBuffer());
      return route.fulfill({ status: upstream.status, headers, body });
    });

    await lanPage.goto(`${lanOrigin}${personRoute}`);
    await lanPage.getByRole("heading", { level: 1, name: "Alice Sample" }).waitFor();
    assert.equal(await lanPage.evaluate(() => globalThis.location.hostname), "192.168.1.50");

    // Single-file Unlist dialog for file with `location` AND file with fallback `path` only.
    for (const filename of ["alice.cram", "fallback_only.vcf.gz"]) {
      const row = lanPage.locator(".source-files > li").filter({ hasText: filename });
      await row.getByLabel(`Actions for ${filename}`).click();
      await row
        .getByRole("button", { name: new RegExp(`^Remove ${filename.replaceAll(".", "\\.")} from Genome`) })
        .click();
      const dialog = lanPage.getByRole("dialog");
      await dialog.getByRole("heading", { name: "Remove this file from Genome?", exact: true }).waitFor();
      await dialog
        .getByText(
          "To delete this file yourself and free disk space, remove it manually in your file manager (Finder, File Explorer, or your system file manager).",
          { exact: true }
        )
        .waitFor();
      const dialogText = (await dialog.textContent()) ?? "";
      assert.equal(dialogText.includes(secretLocation), false, `Must not leak location path in ${filename} dialog`);
      assert.equal(dialogText.includes(secretFallbackPath), false, `Must not leak fallback path in ${filename} dialog`);
      assert.equal(await dialog.getByRole("button", { name: "Show in folder", exact: true }).count(), 0);
      await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
      await dialog.waitFor({ state: "hidden" });
    }

    // BatchUnlistDialog with both files selected.
    const cramRow = lanPage.locator(".source-files > li").filter({ hasText: "alice.cram" });
    const vcfRow = lanPage.locator(".source-files > li").filter({ hasText: "fallback_only.vcf.gz" });
    await cramRow.getByLabel("Select alice.cram").check();
    await vcfRow.getByLabel("Select fallback_only.vcf.gz").check();
    await lanPage.getByRole("button", { name: "Remove 2 files from Genome…" }).click();
    const batchDialog = lanPage.getByRole("dialog");
    await batchDialog.getByRole("heading", { name: "Remove 2 files from Genome?" }).waitFor();
    await batchDialog
      .getByText(
        "To delete these files yourself and free disk space, remove them manually in your file manager (Finder, File Explorer, or your system file manager).",
        { exact: true }
      )
      .waitFor();
    const batchText = (await batchDialog.textContent()) ?? "";
    assert.equal(batchText.includes(secretLocation), false, "BatchUnlistDialog must not leak location path on LAN");
    assert.equal(batchText.includes(secretFallbackPath), false, "BatchUnlistDialog must not leak fallback path on LAN");
    assert.equal(await batchDialog.getByRole("button", { name: "Show in folder", exact: true }).count(), 0);
    await batchDialog.getByRole("button", { name: "Cancel", exact: true }).click();

    // 2. Remote session (remote: true): unlist actions and local paths are completely unreachable.
    const remotePage = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    t.after(() => remotePage.close());
    await remotePage.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-remote-privacy";
    });
    await remotePage.route("**/api/next/settings*", (route) =>
      route.fulfill({ json: { remote: true, network: { consent: "deferred" }, values: {} } })
    );
    await remotePage.route("**/api/next/library*", (route) => route.fulfill({ json: libraryPayload }));
    await remotePage.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
    await remotePage.goto(`${previewUrl}${personRoute}`);
    await remotePage.getByRole("heading", { level: 1, name: "Alice Sample" }).waitFor();
    await remotePage.locator(".source-files").getByText("alice.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    await remotePage.locator(".source-files").getByText("fallback_only.vcf.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    assert.equal(await remotePage.getByRole("checkbox", { name: /^Select / }).count(), 0);
    assert.equal(await remotePage.getByRole("button", { name: /^Remove .* from Genome/ }).count(), 0);
    assert.equal(await remotePage.getByRole("button", { name: "Show in folder", exact: true }).count(), 0);
    const remoteBodyText = (await remotePage.locator("main").textContent()) ?? "";
    assert.equal(remoteBodyText.includes(secretLocation), false, "Remote session must not leak location path");
    assert.equal(remoteBodyText.includes(secretFallbackPath), false, "Remote session must not leak fallback path");
  }
);

test("#3170: entry-local read diagnostics explain defaults and unresolved choices", { timeout: 60_000 }, async (t) => {
  const { people } = await startMetadataFixture();
  Object.assign(people[0], {
    read_defaults_unresolved: true,
    read_diagnostics: {
      status: "complete_pair",
      selected: ["/data/Alice/lane_R1.fq", "/data/Alice/lane_R2.fq"],
      alternative_sets: 2,
      choice: "default",
      warnings: [],
    },
  });
  const [url, browser] = await runConcurrent([getSharedPreviewUrl(), launchBrowser(t)]);
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  await page.goto(`${url}${personRoute}`);
  await page.getByRole("heading", { name: "Alice Sample" }).waitFor();
  await page
    .locator(".read-diagnostic")
    .filter({ hasText: "Default read set: /data/Alice/lane_R1.fq + /data/Alice/lane_R2.fq." })
    .waitFor();
  await page.locator(".read-diagnostic").filter({ hasText: "2 other read sets are available." }).waitFor();
  await page.locator(".read-diagnostic").filter({ hasText: "Some saved read choices could not be applied." }).waitFor();
  assert.equal(
    (await page.locator(".read-diagnostic").allTextContents()).filter((note) => note.includes("Set as default")).length,
    1
  );
  await assertMainFits(page);
  await mkdir(new URL("../../../out/3170/", import.meta.url), { recursive: true });
  await page.screenshot({
    path: fileURLToPath(new URL("../../../out/3170/read-diagnostics.png", import.meta.url)),
    fullPage: true,
  });
});

test("#2785: busy person file removal uses the same disabled colors as other toolbar actions", async (t) => {
  await startMetadataFixture();
  const [url, browser] = await runConcurrent([getSharedPreviewUrl(), launchBrowser(t)]);
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  t.after(() => page.close());
  await page.goto(`${url}/next/`);
  await page.locator(".person-nav", { hasText: "Alice Sample" }).click();
  await page.getByRole("heading", { name: "Alice Sample", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
  await page.getByLabel("Select alice_realigned.bam", { exact: true }).check();
  const held = Promise.withResolvers();
  const requested = Promise.withResolvers();
  await page.route("**/v1/library/files/origin", async (route) => {
    requested.resolve();
    await held.promise;
    await route.continue();
  });
  try {
    await page.getByRole("button", { name: "Mark as lab original", exact: true }).click();
    await requested.promise;
    const remove = page.locator(".person-files-toolbar .danger-btn");
    const normal = page.getByRole("button", { name: "Mark as generated", exact: true });
    assert.equal(await remove.isDisabled(), true);
    assert.equal(await normal.isDisabled(), true);
    const colors = (element) => {
      const style = globalThis.getComputedStyle(element);
      return { color: style.color, border: style.borderTopColor };
    };
    assert.deepEqual(await remove.evaluate(colors), await normal.evaluate(colors));
  } finally {
    held.resolve();
  }
  await page.getByText("Marked 1 file as lab.", { exact: true }).waitFor();
});
