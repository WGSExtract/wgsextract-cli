import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

globalThis.localStorage ??= { getItem: () => null, setItem() {} };
globalThis.window ??= { innerHeight: 900 };
globalThis.document ??= { querySelector: () => null };

const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { runAction } = await import("../dist/web/src/client/operations-actions.js");
const { cancelPendingAlreadyRun, forceRunPendingAlreadyRun } = await import("../dist/web/src/client/operations-already-run.js");
const { renderAlreadyRunDialog } = await import("../dist/web/src/client/view/already-run.js");
const { localizationLabels, parseTomlStrings } = await import("../dist/shared/localization.js");

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const englishLabels = localizationLabels(parseTomlStrings(await readFile(path.join(repoRoot, "resources/BuiltinStrings/strings.en.toml"), "utf8")));

const baseManifest = {
  id: "tool",
  displayName: "Tool",
  pages: [],
  resultDocument: {
    format: "wgsextract.result/1",
    executables: ["tool"],
    arguments: ["--result-file", "{{resultDocumentPath}}"],
    cardArguments: ["--card"],
  },
};

test("client opens cached HTML directly for display actions and prompts before force-rerunning output-only actions", async (t) => {
  const requests = [];
  let serverResponse = { kind: "display", openPath: "/out/report.html", outputs: ["report.html"] };
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const body = JSON.parse(init?.body ?? "{}");
    requests.push({ url, body });
    if (url === "/api/existing-output") {
      return new Response(JSON.stringify(serverResponse));
    }
    if (url === "/api/result/open") {
      return new Response(JSON.stringify({ ok: true }));
    }
    if (url === "/api/run/stream") {
      const lines = [{ type: "start", command: "tool" }, { type: "complete", result: { exitCode: 0, command: "tool" } }];
      return new Response(lines.map((line) => JSON.stringify(line)).join("\n"));
    }
    throw new Error(`Unexpected URL: ${url}`);
  };
  t.after(() => { globalThis.fetch = originalFetch; });

  Object.assign(state, createInitialState(), { manifest: baseManifest, labels: englishLabels });
  const ctx = { fieldValues: { bam_path: "/data/s.bam" }, checkedOptions: {}, configValues: {}, rowValues: {} };
  const ref = { pageID: "workflows", sectionID: "reports", actionID: "report" };
  const action = { id: "report", title: "Report", openOutput: ["report_html"], command: { executable: "tool", arguments: ["report", "make", "--input", "{{bam_path}}"] } };

  // Display reuse opens the report without running /api/run/stream and keeps Force Run Again available.
  await runAction(action, ctx, ref);
  assert.deepEqual(requests.map((r) => r.url), ["/api/existing-output", "/api/result/open"]);
  assert.equal(requests[1].body.path, "/out/report.html");
  assert.ok(state.pendingAlreadyRun, "openOutput-only reuse still offers Force Run Again");
  cancelPendingAlreadyRun();
  assert.equal(state.pendingAlreadyRun, null);

  // Output-only reuse opens the already-run pop-up; Cancel keeps it from running; Force Run Again runs with force=true.
  requests.length = 0;
  serverResponse = { kind: "already-run", outputs: ["sample_MT.bam"] };
  const extract = { id: "region-mt", title: "Extract MT", command: { executable: "tool", arguments: ["extract", "region", "--input", "{{bam_path}}"] } };
  await runAction(extract, ctx, { pageID: "extract", sectionID: "regions", actionID: "region-mt" });
  assert.deepEqual(requests.map((r) => r.url), ["/api/existing-output"]);
  const dialog = renderAlreadyRunDialog();
  assert.match(dialog, /Command already run/);
  assert.match(dialog, /<li>sample_MT\.bam<\/li>/);
  assert.match(dialog, /data-already-run-force[^>]*>Force Run Again</);
  assert.match(dialog, /data-already-run-cancel>Cancel</);

  cancelPendingAlreadyRun();
  assert.equal(state.pendingAlreadyRun, null);
  assert.deepEqual(requests.map((r) => r.url), ["/api/existing-output"]);

  await runAction(extract, ctx, { pageID: "extract", sectionID: "regions", actionID: "region-mt" });
  await forceRunPendingAlreadyRun();
  assert.equal(state.pendingAlreadyRun, null);
  const streamReq = requests.find((r) => r.url === "/api/run/stream");
  assert.ok(streamReq, "Force Run Again submits /api/run/stream");
  assert.equal(streamReq.body.force, true);
});

test("Force Run Again preserves skipExistingCheck and forceRerun across prerequisite prompts", async (t) => {
  const { continuePendingPrerequisites } = await import("../dist/web/src/client/operations-prerequisites-dialog.js");
  const requests = [];
  let missingCalls = 0;
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const body = JSON.parse(init?.body ?? "{}");
    requests.push({ url, body });
    if (url === "/api/prerequisites") {
      missingCalls += 1;
      return new Response(JSON.stringify({
        missing: missingCalls === 1 ? [{ id: "hs38", kind: "reference", name: "hs38" }] : [],
      }));
    }
    if (url === "/api/run/stream") {
      const lines = [{ type: "start", command: "tool" }, { type: "complete", result: { exitCode: 0, command: "tool" } }];
      return new Response(lines.map((line) => JSON.stringify(line)).join("\n"));
    }
    throw new Error(`Unexpected URL: ${url}`);
  };
  t.after(() => { globalThis.fetch = originalFetch; });

  const prereqManifest = { ...baseManifest, prerequisites: { command: { executable: "tool", arguments: ["tools", "needs"] } } };
  Object.assign(state, createInitialState(), { manifest: prereqManifest, labels: englishLabels });
  const ctx = { fieldValues: { bam_path: "/data/s.bam" }, checkedOptions: {}, configValues: {}, rowValues: {} };
  const ref = { pageID: "extract", sectionID: "regions", actionID: "region-mt" };
  const extract = { id: "region-mt", title: "Extract MT", command: { executable: "tool", arguments: ["extract", "region", "--input", "{{bam_path}}"] } };

  await runAction(extract, ctx, ref, { skipExistingCheck: true, forceRerun: true });
  assert.equal(state.pendingPrerequisites?.skipExistingCheck, true);
  assert.equal(state.pendingPrerequisites?.forceRerun, true);
  await continuePendingPrerequisites();
  assert.equal(requests.some((r) => r.url === "/api/existing-output"), false);
  const streamReq = requests.find((r) => r.url === "/api/run/stream");
  assert.ok(streamReq, "Continue after prerequisites still runs /api/run/stream");
  assert.equal(streamReq.body.force, true);
});
