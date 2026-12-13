import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.window = { innerHeight: 900 };
globalThis.document = { querySelector: () => null };

const { loadLocalizedBundleFixture } = await import("./manifest-fixture.mjs");
const { exampleBundleCopy } = await import("./example-bundle.mjs");
const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { runAction } = await import("../dist/web/src/client/operations.js");
const { cancelPendingPrerequisites, continuePendingPrerequisites, installPendingPrerequisites } = await import("../dist/web/src/client/operations-prerequisites-dialog.js");
const { renderPrerequisitesDialog } = await import("../dist/web/src/client/view/prerequisites.js");
const { localizationLabels, parseTomlStrings } = await import("../dist/shared/localization.js");

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const englishLabels = localizationLabels(parseTomlStrings(await readFile(path.join(repoRoot, "resources/BuiltinStrings/strings.en.toml"), "utf8")));
const cram = "/data/sample.cram";
const hs37d5 = { id: "hs37d5", kind: "genome", name: "hs37d5", installArguments: ["ref", "library", "--install", "hs37d5"] };

function manifest() {
  return {
    id: "tool",
    displayName: "Tool",
    pages: [],
    prerequisites: {
      command: { executable: "tool", arguments: ["needs", "--"] },
      executables: { tool: [], "tool-calls": ["calls"] },
      kindLabels: { genome: "%{name} reference genome" },
    },
  };
}

const context = { fieldValues: { bam_path: cram }, checkedOptions: {}, configValues: {}, rowValues: {} };

function fakeServer(t, missing, onCheck = () => {}) {
  const requests = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const body = JSON.parse(init.body ?? "{}");
    requests.push({ url, body });
    if (url === "/api/prerequisites") {
      onCheck();
      return new Response(JSON.stringify({ missing: missing.current }));
    }
    if (url === "/api/prerequisites/install/stream") {
      missing.current = [];
    }
    const lines = [{ type: "start", command: url }, { type: "complete", result: { exitCode: 0, command: url } }];
    return new Response(lines.map((line) => JSON.stringify(line)).join("\n"));
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
  });
  return requests;
}

function holdBack(t, missing, onCheck) {
  Object.assign(state, createInitialState(), { manifest: manifest(), labels: englishLabels });
  const requests = fakeServer(t, missing, onCheck);
  const action = { id: "info", title: "Info", command: { executable: "tool", arguments: ["info", "--input", "{{bam_path}}"] } };
  const reference = { pageID: "main", sectionID: "info", actionID: "info" };
  return { action, reference, requests, urls: () => requests.map((request) => request.url) };
}

test("an action whose reference genome is missing doesn't run; the dialog names it", async (t) => {
  const missing = { current: [hs37d5] };
  const { action, reference, urls } = holdBack(t, missing);

  await runAction(action, context, reference);

  assert.deepEqual(urls(), ["/api/prerequisites"]);
  const dialog = renderPrerequisitesDialog();
  assert.match(dialog, /<li>hs37d5 reference genome<\/li>/);
  assert.match(dialog, /data-prerequisites-install[^>]*>Install and Continue</);
  assert.match(dialog, /data-prerequisites-continue>Continue</);
  assert.match(dialog, /data-prerequisites-cancel>Cancel</);

  cancelPendingPrerequisites();
  assert.equal(state.pendingPrerequisites, null);
  assert.deepEqual(urls(), ["/api/prerequisites"]);
});

test("Install and Continue installs the genome, then runs the action", async (t) => {
  const missing = { current: [hs37d5] };
  const { action, reference, requests, urls } = holdBack(t, missing);
  await runAction(action, context, reference);

  await installPendingPrerequisites();

  assert.deepEqual(urls(), ["/api/prerequisites", "/api/prerequisites", "/api/prerequisites/install/stream", "/api/prerequisites", "/api/run/stream"]);
  assert.equal(requests[2].body.id, "hs37d5");
  assert.equal(state.pendingPrerequisites, null);
});

test("Install and Continue skips what was installed while the dialog was open, and runs the action", async (t) => {
  const missing = { current: [hs37d5] };
  const { action, reference, urls } = holdBack(t, missing);
  await runAction(action, context, reference);
  missing.current = [];

  await installPendingPrerequisites();

  assert.deepEqual(urls(), ["/api/prerequisites", "/api/prerequisites", "/api/prerequisites", "/api/run/stream"]);
});

test("a check that finishes after another bundle was loaded neither runs the action nor opens the dialog", async (t) => {
  const missing = { current: [] };
  const { action, reference, urls } = holdBack(t, missing, () => {
    state.manifest = manifest();
  });

  await runAction(action, context, reference);

  assert.deepEqual(urls(), ["/api/prerequisites"]);
  assert.equal(state.pendingPrerequisites, null);
});

test("Continue re-checks: still missing keeps the dialog and says so; once installed the action runs", async (t) => {
  const missing = { current: [hs37d5] };
  const { action, reference, urls } = holdBack(t, missing);
  await runAction(action, context, reference);

  await continuePendingPrerequisites();
  assert.deepEqual(urls(), ["/api/prerequisites", "/api/prerequisites"]);
  assert.match(renderPrerequisitesDialog(), /It still isn&#39;t installed/);

  missing.current = [];
  await continuePendingPrerequisites();
  assert.deepEqual(urls(), ["/api/prerequisites", "/api/prerequisites", "/api/prerequisites", "/api/run/stream"]);
});

test("data the app can't install offers no Install button", async (t) => {
  const { action, reference } = holdBack(t, { current: [{ ...hs37d5, installArguments: null }] });

  await runAction(action, context, reference);

  assert.doesNotMatch(renderPrerequisitesDialog(), /data-prerequisites-install/);
});

test("WGSExtract Viewer action checks its BAM/CRAM reference genome and offers Install and Continue, Continue, or Cancel", async (t) => {
  const workspace = await exampleBundleCopy(t);
  const bundle = await loadLocalizedBundleFixture("en", repoRoot, workspace);
  const viewBam = bundle.manifest.pages
    .flatMap((page) => page.sections ?? [])
    .flatMap((section) => section.actions ?? [])
    .find((action) => action.id === "view-bam");
  assert.ok(viewBam, "view-bam action exists");

  const clientMissing = { current: [hs37d5] };
  Object.assign(state, createInitialState(), { manifest: bundle.manifest, labels: englishLabels, fieldValues: { bam_path: cram } });
  const requests = fakeServer(t, clientMissing);
  const reference = { pageID: "info-bam", sectionID: "info-commands", actionID: "view-bam" };

  await runAction(viewBam, context, reference);
  const dialog = renderPrerequisitesDialog();
  assert.match(dialog, /<li>hs37d5 reference genome<\/li>/);
  assert.match(dialog, /data-prerequisites-install[^>]*>Install and Continue</);
  assert.match(dialog, /data-prerequisites-continue>Continue</);
  assert.match(dialog, /data-prerequisites-cancel>Cancel</);

  cancelPendingPrerequisites();
  assert.equal(state.pendingPrerequisites, null);

  await runAction(viewBam, context, reference);
  await continuePendingPrerequisites();
  assert.ok(state.pendingPrerequisites?.stillMissing);

  clientMissing.current = [];
  await continuePendingPrerequisites();
  assert.equal(state.pendingPrerequisites, null);
  assert.equal(requests.some((request) => request.url === "/api/run/stream"), false, "viewer opens locally without /api/run/stream");

  clientMissing.current = [hs37d5];
  await runAction(viewBam, context, reference);
  await installPendingPrerequisites();
  assert.equal(state.pendingPrerequisites, null);
  assert.equal(requests.some((request) => request.url === "/api/prerequisites/install/stream" && request.body.id === "hs37d5"), true);
});
