import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

globalThis.localStorage = { getItem() { return null; }, setItem() {} };
globalThis.window = { innerHeight: 900 };
globalThis.document = { querySelector() { return null; }, querySelectorAll() { return []; } };

const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { clearFileStateCache, clearStorageSummaryCache, requestStorageSummary } = await import("../dist/web/src/client/operations-data.js");
const { renderActions } = await import("../dist/web/src/client/view/actions.js");
const { renderLibraryList } = await import("../dist/web/src/client/view/library-list.js");
const { renderSettingsStorageSection } = await import("../dist/web/src/client/view/settings.js");
const { renderPage } = await import("../dist/web/src/client/view/page.js");

const toolsPage = JSON.parse(readFileSync(new URL("../../examples/WGSExtract/pages/tools.json", import.meta.url), "utf8"));

function resetState() {
  Object.assign(state, createInitialState(), { manifest: { pages: [toolsPage] }, labels: {}, bundleRootPath: "/bundle", uiMode: "advanced" });
  clearFileStateCache();
  clearStorageSummaryCache();
}

/** Records the daemon requests the client makes, answering each with an empty object. */
function recordRequests(t) {
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url, body: init?.body ? JSON.parse(init.body) : undefined });
    return Response.json({ values: {} });
  });
  return requests;
}

async function settle() {
  for (let turn = 0; turn < 5; turn += 1) await new Promise((resolve) => setTimeout(resolve, 0));
}

test("#2914: Tools table rows whose actions read no file state request none", async (t) => {
  resetState();
  const requests = recordRequests(t);
  const control = toolsPage.sections.flatMap((section) => section.controls ?? []).find((candidate) => candidate.id === "tools");
  assert.ok(control?.rowActions?.length, "the Tools table has row actions");
  const rows = ["bwa", "samtools", "bcftools"].map((tool) => ({ id: tool, title: tool, values: { tool, path: `/opt/tools/bin/${tool}`, status: "installed" } }));

  const html = renderLibraryList({ ...control, rows }, {}, { pageID: "tools", sectionID: "tool-management" });
  await settle();

  assert.match(html, /bwa/);
  assert.deepEqual(requests.map(({ url }) => url), []);
});

test("#2914: actions that read file state still request it, once per context", async (t) => {
  resetState();
  const requests = recordRequests(t);
  const owner = { pageID: "info-bam", sectionID: "bam-commands" };
  const sort = { id: "bam-sort", title: "Sort", command: { executable: "samtools", arguments: ["sort", "{{bam_path}}"] }, visibleWhen: [{ placeholder: "bam_path.isSorted", notEquals: "true" }] };
  const context = { fieldValues: { bam_path: "/data/sample.bam" }, configValues: {}, rowValues: {} };

  renderActions([sort], context, owner);
  renderActions([sort], context, owner);
  await settle();

  assert.deepEqual(requests.map(({ url }) => url), ["/api/file-state"]);
  assert.equal(requests[0].body.context.fieldValues.bam_path, "/data/sample.bam");
  assert.deepEqual([...state.fileStateValues.values()], [{}]);
});

test("#2914: Settings calculates storage use only when asked, then keeps it current", async (t) => {
  resetState();
  state.labels = { nextSettingsStrings: { checkUsage: "Check disk use", refreshUsage: "Refresh disk use" } };
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    requests.push(url);
    return Response.json({ totalBytes: 2048, appData: { bytes: 1024, path: "/app" }, runtime: { bytes: 512, path: "/runtime" }, workspace: { bytes: 512, path: "/workspace" } });
  });

  const unrequested = renderSettingsStorageSection();
  await settle();
  assert.deepEqual(requests, []);
  assert.match(unrequested, /data-storage-summary-check[^>]*>Check disk use</);

  requestStorageSummary();
  renderSettingsStorageSection();
  await settle();
  assert.deepEqual(requests, ["/api/storage/summary"]);
  assert.match(renderSettingsStorageSection(), /data-storage-summary-check[^>]*>Refresh disk use</);
  assert.match(renderSettingsStorageSection(), /2(\.0)? KB/);

  // A finished action or a settings change drops the summary; once asked for, it is calculated again.
  clearStorageSummaryCache();
  renderSettingsStorageSection();
  await settle();
  assert.deepEqual(requests, ["/api/storage/summary", "/api/storage/summary"]);

  // The Refresh button calculates again even when nothing went stale.
  requestStorageSummary();
  renderSettingsStorageSection();
  await settle();
  assert.equal(requests.length, 3);
});

test("#2914: a collapsed section's data source loads only once the section is opened", async (t) => {
  resetState();
  const requests = recordRequests(t);
  const page = {
    id: "info-bam",
    title: "BAM",
    sections: [
      { id: "coverage", title: "Coverage", dataSource: { path: "scripts/coverage.sh" }, controls: [{ id: "coverage_note", kind: "text", label: "Note" }] },
      { id: "methylation", title: "Methylation", dataSource: { path: "scripts/state.sh" }, visibleWhen: [{ placeholder: "methylationReady", equals: "true" }] },
    ],
  };
  state.manifest = { pages: [page] };

  const collapsed = renderPage(page);
  await settle();
  assert.match(collapsed, /Coverage/);
  // The section whose visibility its data source decides still loads while collapsed.
  assert.deepEqual(requests.map(({ body }) => body.source.sectionID), ["methylation"]);

  state.sectionExpansion["info-bam/coverage"] = true;
  renderPage(page);
  await settle();
  assert.deepEqual(requests.map(({ body }) => body.source.sectionID), ["methylation", "coverage"]);
  assert.ok(state.dataSourcePayloads.has("section:coverage"));
});
