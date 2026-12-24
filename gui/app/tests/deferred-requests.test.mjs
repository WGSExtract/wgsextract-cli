import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

globalThis.localStorage = { getItem() { return null; }, setItem() {} };
globalThis.window = { innerHeight: 900 };
globalThis.document = { querySelector() { return null; }, querySelectorAll() { return []; } };

const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { clearDataSourceCache, clearFileStateCache, clearStorageSummaryCache, requestStorageSummary } = await import("../dist/web/src/client/operations-data.js");
const { renderActions } = await import("../dist/web/src/client/view/actions.js");
const { renderControl } = await import("../dist/web/src/client/view/controls.js");
const { renderLibraryList } = await import("../dist/web/src/client/view/library-list.js");
const { invalidateAfterAction, invalidateAfterFieldChange } = await import("../dist/web/src/client/list-cache.js");
const { renderSettingsStorageSection } = await import("../dist/web/src/client/view/settings.js");
const { renderPage, renderSection } = await import("../dist/web/src/client/view/page.js");
const { bindNavigationEvents } = await import("../dist/web/src/client/navigation-events.js");

const toolsPage = JSON.parse(readFileSync(new URL("../../examples/WGSExtract/pages/tools.json", import.meta.url), "utf8"));
const datasetsPage = JSON.parse(readFileSync(new URL("../../examples/WGSExtract/pages/datasets.json", import.meta.url), "utf8"));

function resetState() {
  Object.assign(state, createInitialState(), { manifest: { pages: [toolsPage] }, labels: {}, bundleRootPath: "/bundle", uiMode: "advanced" });
  clearFileStateCache();
  clearDataSourceCache();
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

test("#2914: My Genomes previews only last successful rows and never carries them to a different folder", async (t) => {
  resetState();
  state.manifest.pages.push(datasetsPage);
  const section = datasetsPage.sections.find(({ id }) => id === "mygenomes-library");
  const control = section.controls.find(({ id }) => id === "mygenomes_entries");
  const replies = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    assert.equal(url, "/api/datasource");
    const reply = Promise.withResolvers();
    replies.push(reply);
    return reply.promise;
  });
  const render = () => renderControl(control, {}, { pageID: datasetsPage.id, sectionID: section.id });
  render();
  replies[0].resolve(Response.json({ rows: [{ id: "original", title: "Original sample", values: { name: "Original sample", kind: "genome" } }] }));
  await settle();
  assert.match(render(), /data-action-id="mygenomes-select"/);

  invalidateAfterAction({ command: { arguments: ["library", "remove"] } }, datasetsPage.id);
  const preview = render();
  assert.match(preview, /Original sample/);
  assert.doesNotMatch(preview, /data-action-id=/);
  render();
  assert.equal(replies.length, 2, "repeated renders must not start another refresh");

  state.fieldValues.mygenomes_library = "/different";
  invalidateAfterFieldChange(["mygenomes_library"]);
  assert.doesNotMatch(render(), /Original sample/);
  replies[1].resolve(Response.json({ rows: [{ id: "late", values: { name: "Late response" } }] }));
  replies[2].resolve(Response.json({ rows: [{ id: "new", title: "New sample", values: { name: "New sample", kind: "genome" } }] }));
  await settle();
  assert.match(render(), /New sample/);
  assert.doesNotMatch(render(), /Late response|Original sample/);
});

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

/** Two pages whose sections share the ID "summary" but run different data sources. */
function pagesSharingSectionID() {
  const section = (path) => ({
    id: "summary",
    title: "Summary",
    dataSource: { path },
    actions: [{ id: "use-ready", title: "Use the ready result", command: { executable: "/bin/echo", arguments: [] }, visibleWhen: [{ placeholder: "ready", equals: "true" }] }],
  });
  return [{ id: "page-a", title: "A", sections: [section("scripts/a.sh")] }, { id: "page-b", title: "B", sections: [section("scripts/b.sh")] }];
}

test("#2914: a collapsed section shows no setup failure another page's data source left under its ID", async (t) => {
  resetState();
  const [pageA, pageB] = pagesSharingSectionID();
  state.manifest = { pages: [pageA, pageB] };
  const requests = [];
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    const { source } = JSON.parse(init.body);
    requests.push(source.pageID);
    return source.pageID === "page-a"
      ? Response.json({ error: "raw", dataSourceError: { code: "setup-required", details: "page A needs setup" } }, { status: 500 })
      : Response.json({ values: { ready: "false" } });
  });
  state.sectionExpansion["page-a/summary"] = true;
  renderSection(pageA.sections[0], pageA);
  await settle();
  const reportedA = [];
  renderSection(pageA.sections[0], pageA, new Map(), [], (details) => reportedA.push(details));
  assert.deepEqual(reportedA, ["page A needs setup"]);

  const reportedB = [];
  renderSection(pageB.sections[0], pageB, new Map(), [], (details) => reportedB.push(details));
  assert.deepEqual(reportedB, []);
  assert.equal(state.dataSourceErrors.has("section:summary"), false);
  assert.deepEqual(requests, ["page-a"]);

  state.sectionExpansion["page-b/summary"] = true;
  renderSection(pageB.sections[0], pageB, new Map(), [], (details) => reportedB.push(details));
  await settle();
  const expanded = renderSection(pageB.sections[0], pageB, new Map(), [], (details) => reportedB.push(details));
  assert.deepEqual(reportedB, []);
  assert.deepEqual(requests, ["page-a", "page-b"]);
  assert.doesNotMatch(expanded, /data-retry-source/);
});

test("#2914: a collapsed section opened while its data source loads never uses another page's values", async (t) => {
  resetState();
  const [pageA, pageB] = pagesSharingSectionID();
  state.manifest = { pages: [pageA, pageB] };
  let answerPageB;
  t.mock.method(globalThis, "fetch", (_url, init) => {
    const { source } = JSON.parse(init.body);
    if (source.pageID === "page-a") return Promise.resolve(Response.json({ values: { ready: "true" } }));
    return new Promise((resolve) => { answerPageB = () => resolve(Response.json({ values: { ready: "false" } })); });
  });
  state.sectionExpansion["page-a/summary"] = true;
  renderSection(pageA.sections[0], pageA);
  await settle();
  assert.match(renderSection(pageA.sections[0], pageA), /Use the ready result/);

  renderSection(pageB.sections[0], pageB);
  assert.equal(state.dataSourcePayloads.has("section:summary"), false);

  state.sectionExpansion["page-b/summary"] = true;
  const loading = renderSection(pageB.sections[0], pageB);
  assert.ok(state.loadingDataSources.has("section:summary"));
  assert.doesNotMatch(loading, /Use the ready result/);

  answerPageB();
  await settle();
  assert.doesNotMatch(renderSection(pageB.sections[0], pageB), /Use the ready result/);
});

test("#2914: selecting the Settings storage button asks for storage use", async (t) => {
  resetState();
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    requests.push(url);
    return Response.json({ totalBytes: 0 });
  });
  const frames = [];
  const previous = { Element: globalThis.Element, requestAnimationFrame: globalThis.requestAnimationFrame, window: globalThis.window };
  globalThis.requestAnimationFrame = (callback) => { frames.push(callback); };
  globalThis.window = { ...previous.window, addEventListener() {} };
  class FakeElement {
    constructor(selector) { this.selector = selector; }
    closest(selector) { return selector.split(", ").includes(this.selector) ? this : null; }
    matches(selector) { return selector === this.selector; }
  }
  globalThis.Element = FakeElement;
  t.after(() => Object.assign(globalThis, previous));
  const listeners = {};
  const root = {
    inert: false,
    contains: () => true,
    addEventListener(type, listener) { (listeners[type] ??= []).push(listener); },
  };

  bindNavigationEvents(root, async () => {});
  renderSettingsStorageSection();
  await settle();
  assert.deepEqual(requests, []);

  for (const listener of listeners.click) listener({ target: new FakeElement("[data-storage-summary-check]") });
  assert.equal(frames.length, 1, "the click schedules one render");
  renderSettingsStorageSection();
  await settle();
  assert.deepEqual(requests, ["/api/storage/summary"]);
});
