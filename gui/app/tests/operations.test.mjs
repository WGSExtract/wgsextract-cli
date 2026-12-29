import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { exploreSchedules } from "./support/schedule.mjs";

globalThis.localStorage = {
  getItem() {
    return null;
  },
  setItem() {},
};
globalThis.window = { innerHeight: 900 };
globalThis.document = {
  querySelector() {
    return null;
  },
};

const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { configSettingChanged, ensureDataSource, fieldValueChanged, openBundleWorkspace, retryDataSource, runAction, runSetup } = await import("../dist/web/src/client/operations.js");
const { actionStatusRefKey, beginActionPrecheckRender, endActionPrecheckRender, ensureActionPrecheck } = await import("../dist/web/src/client/operations-data.js");
const { blockSetupDuringContextChange } = await import("../dist/web/src/client/operations-setup.js");
const { ensureSetupPreflight } = await import("../dist/web/src/client/operations-setup-preflight.js");
const { renderIconTitle, renderInlineError } = await import("../dist/web/src/client/model.js");
const { renderActions } = await import("../dist/web/src/client/view/actions.js");
const { renderConfigSetting } = await import("../dist/web/src/client/view/config-editor.js");
const { renderDropdownControl, renderTextControl } = await import("../dist/web/src/client/view/controls.js");
const { renderPage } = await import("../dist/web/src/client/view/page.js");
const { renderSettingFolderMoveDialog, renderWorkspaceLocationRows } = await import("../dist/web/src/client/view/workspace-location.js");
const { askToMoveSettingFolder, bindWorkspaceLocationDialog } = await import("../dist/web/src/client/workspace-location.js");
const { runSetFieldsAction } = await import("../dist/web/src/client/field-selection.js");
const { saveConfig } = await import("../dist/web/src/client/operations-config.js");
const { loadBundleFromPicker } = await import("../dist/web/src/client/bundle-loading.js");

/** Lightweight JSON response matching the subset `api()` reads, avoiding undici Response/ReadableStream allocation in schedule loops. */
function jsonResponse(body, status = 200) {
  const payload = JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: "",
    headers: { get: (name) => (name.toLowerCase() === "content-type" ? "application/json" : null) },
    async text() { return payload; },
    async json() { return JSON.parse(payload); },
  };
}

function setupNetworkSettings() {
  return Promise.resolve(jsonResponse({ ...state.networkSettings, consent: "accepted", detectedCost: "unconstrained" }));
}

test("#2102: a second selection does not mix its sample with the first selection's file", async (t) => {
  resetState();
  state.manifest.pages = [
    { id: "first", sections: [{ controls: [{ id: "sample", kind: "text" }, { id: "file", kind: "path" }] }] },
    { id: "second", sections: [] },
  ];
  const firstSave = Promise.withResolvers();
  const release = Promise.withResolvers();
  const snapshots = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "/api/state/save");
    const snapshot = JSON.parse(init.body).state;
    snapshots.push(snapshot);
    if (snapshots.length === 1) {
      firstSave.resolve();
      await release.promise;
    }
    return Response.json({});
  });
  const select = (name, page) => runSetFieldsAction({
    setFields: { sample: name, file: `/${name}.bam` }, openPage: page,
  }, {});
  const older = select("first", "first");
  await firstSave.promise;
  const newer = select("second", "second");
  await new Promise(setImmediate);
  release.resolve();
  await Promise.all([older, newer]);

  assert.deepEqual(snapshots.at(-1).fieldValues, { sample: "second", file: "/second.bam" });
  assert.equal(snapshots.at(-1).selectedPageID, "second");
  const firstCompleted = snapshots.findIndex(({ fieldValues, selectedPageID }) =>
    fieldValues.sample === "first" && fieldValues.file === "/first.bam" && selectedPageID === "first");
  assert.ok(firstCompleted >= 0);
  assert.ok(snapshots.findIndex(({ selectedPageID }) => selectedPageID === "second") > firstCompleted);
});

function resetState() {
  Object.assign(state, createInitialState(), {
    manifest: {
      setup: {
        steps: [
          { id: "install", kind: "setupScript", label: "Install tool", value: "scripts/install.sh" },
          { id: "check", kind: "pixiRun", label: "Check deps", value: "wgsextract", arguments: ["tools", "check"] },
        ],
      },
    },
    labels: {
      setupTitle: "Setup",
      setupRunningTitle: "Running setup...",
      terminalMainTabTitle: "Main",
    },
    bundleRootPath: "/bundle",
  });
}

test("Settings toggles display native and form-encoded boolean values correctly", () => {
  resetState();
  const control = { id: "settings" };
  const setting = { id: "enabled", kind: "toggle", label: "Enabled", value: false };
  for (const [value, checked] of [[true, true], ["true", true], [false, false], ["false", false]]) {
    state.configValues = { "settings.enabled": value };
    const html = renderConfigSetting(control, setting, {});
    assert.equal(/type="checkbox"\s+checked/.test(html), checked);
  }
});

test("#1992: saving a Classic preference does not erase Next's completed setup", async (t) => {
  resetState();
  const { persistBundleState } = await import("../dist/web/src/client/operations-state.js");
  const persisted = { setupRun: { status: "ok", results: [] } };
  t.mock.method(globalThis, "fetch", async (_url, { body }) => {
    Object.assign(persisted, JSON.parse(body).state);
    return Response.json(persisted);
  });
  state.colorTheme = "dark";
  await persistBundleState();
  assert.equal(persisted.colorTheme, "dark");
  assert.equal(persisted.setupRun?.status, "ok");
});

test("persistBundleState omits controls with persist: false while keeping their in-memory values", async (t) => {
  resetState();
  const { persistBundleState } = await import("../dist/web/src/client/operations-state.js");
  state.manifest = {
    id: "test",
    name: "Test",
    pages: [{
      id: "datasets",
      title: "My Genomes",
      sections: [{
        id: "add",
        controls: [
          { id: "kept_field", kind: "text", label: "Kept" },
          { id: "mygenomes_scan_path", kind: "path", label: "Results Folder", persist: false },
          { id: "mygenomes_proposals_removed", kind: "hidden", label: "Removed", persist: false },
          { id: "transient_checks", kind: "checkboxGroup", label: "Checks", persist: false, options: [{ id: "a", title: "A" }] },
        ],
      }],
    }],
  };
  state.fieldValues = {
    kept_field: "keep-me",
    mygenomes_scan_path: "/lab/results/batch",
    mygenomes_proposals_removed: "22731",
  };
  state.autoFilledFieldIDs = new Set(["kept_field", "mygenomes_scan_path"]);
  state.checkedOptions = {
    kept_checks: new Set(["x"]),
    transient_checks: new Set(["a"]),
  };
  let savedPatch;
  t.mock.method(globalThis, "fetch", async (_url, { body }) => {
    savedPatch = JSON.parse(body).state;
    return Response.json(savedPatch);
  });
  await persistBundleState();
  assert.deepEqual(savedPatch.fieldValues, { kept_field: "keep-me" });
  assert.deepEqual(savedPatch.autoFilledFieldIDs, ["kept_field"]);
  assert.deepEqual(savedPatch.checkedOptions, { kept_checks: ["x"] });
  assert.equal(state.fieldValues.mygenomes_scan_path, "/lab/results/batch");
  assert.equal(state.fieldValues.mygenomes_proposals_removed, "22731");
});

test("mygenomes-close-proposals clears scan state, invalidates proposal errors, and omits transient fields from saves", async (t) => {
  resetState();
  const { runSetFieldsAction } = await import("../dist/web/src/client/field-selection.js");
  state.manifest = {
    id: "wgs-extract",
    name: "WGS Extract",
    pages: [{
      id: "datasets",
      title: "My Genomes",
      sections: [
        {
          id: "mygenomes-add",
          controls: [{ id: "mygenomes_scan_path", kind: "path", label: "Results Folder", persist: false }],
        },
        {
          id: "mygenomes-proposals",
          controls: [
            { id: "mygenomes_proposals_selected", kind: "hidden", label: "Checked", persist: false },
            { id: "mygenomes_proposals_removed", kind: "hidden", label: "Removed", persist: false },
            {
              id: "mygenomes_proposals",
              kind: "libraryList",
              label: "Proposed",
              dataSource: { path: "scripts/run-wgsextract.sh", arguments: ["--json", "library", "scan", "{{mygenomes_scan_path}}"] },
            },
          ],
        },
      ],
    }],
  };
  state.fieldValues = {
    kept_field: "keep-me",
    mygenomes_scan_path: "/lab/results/missing-folder/",
    mygenomes_proposals_selected: "sample-a",
    mygenomes_proposals_removed: "22731",
  };
  state.dataSourceErrors.set("control:mygenomes_proposals", { code: "load-failed", details: "Not found: /lab/results/missing-folder" });
  const savedPatches = [];
  t.mock.method(globalThis, "fetch", async (_url, { body }) => {
    const patch = JSON.parse(body).state;
    savedPatches.push(patch);
    return Response.json(patch);
  });
  await runSetFieldsAction({
    id: "mygenomes-close-proposals",
    setFields: {
      mygenomes_scan_path: "",
      mygenomes_proposals_selected: "",
      mygenomes_proposals_removed: "",
    },
  }, { fieldValues: state.fieldValues, checkedOptions: {}, configValues: {}, rowValues: {} });
  assert.equal(state.fieldValues.mygenomes_scan_path, "");
  assert.equal(state.fieldValues.mygenomes_proposals_selected, "");
  assert.equal(state.fieldValues.mygenomes_proposals_removed, "");
  assert.equal(state.dataSourceErrors.has("control:mygenomes_proposals"), false);
  assert.ok(savedPatches.length > 0);
  for (const patch of savedPatches) {
    assert.deepEqual(patch.fieldValues, { kept_field: "keep-me" });
  }
});

test("#1975 collapsing during an Expand all save leaves the section collapsed after reload", async (t) => {
  resetState();
  const { persistSectionExpansion } = await import("../dist/web/src/client/operations-state.js");
  const firstSave = Promise.withResolvers();
  const releaseFirstSave = Promise.withResolvers();
  const persisted = {};
  t.mock.method(globalThis, "fetch", async (_url, { body }) => {
    const { sectionExpansion } = JSON.parse(body).state;
    if (sectionExpansion["bam/formats"]) {
      firstSave.resolve();
      await releaseFirstSave.promise;
    }
    Object.assign(persisted, sectionExpansion);
    return Response.json({ sectionExpansion: persisted });
  });
  const expanded = persistSectionExpansion({ "bam/formats": true, "bam/output": true });
  await firstSave.promise;
  const collapsed = persistSectionExpansion({ "bam/formats": false });
  releaseFirstSave.resolve();
  await Promise.all([expanded, collapsed]);
  assert.deepEqual(persisted, { "bam/formats": false, "bam/output": true });
});

test("#2187: overlapping state saves commit in order without blocking section toggles", async (t) => {
  resetState();
  const { persistBundleState, persistSectionExpansion } = await import("../dist/web/src/client/operations-state.js");
  const firstSave = Promise.withResolvers();
  const releaseFirstSave = Promise.withResolvers();
  const committed = [];
  const persisted = { sectionExpansion: {} };
  t.mock.method(globalThis, "fetch", async (url, { body }) => {
    assert.equal(url, "/api/state/save");
    const payload = JSON.parse(body);
    assert.equal(payload.bundleGeneration, 0);
    if (payload.state.fieldValues?.sample === "first") {
      firstSave.resolve();
      await releaseFirstSave.promise;
    }
    if (payload.state.sectionExpansion) {
      Object.assign(persisted.sectionExpansion, payload.state.sectionExpansion);
    } else {
      Object.assign(persisted, payload.state);
      committed.push(payload.state.fieldValues?.sample);
    }
    return Response.json(persisted);
  });

  state.activePageID = "settings";
  state.fieldValues = { sample: "first" };
  const older = persistBundleState();
  await firstSave.promise;

  state.activePageID = "home";
  state.fieldValues = { sample: "second" };
  const newer = persistBundleState();

  // Section expansion saves must not be blocked behind a held field save.
  await persistSectionExpansion({ "bam/formats": false });
  assert.deepEqual(persisted.sectionExpansion, { "bam/formats": false });

  releaseFirstSave.resolve();
  await Promise.all([older, newer]);
  assert.deepEqual(committed, ["first", "second"]);
  assert.deepEqual(persisted.fieldValues, { sample: "second" });
  assert.equal(persisted.selectedPageID, "home");
});

test("#2187: pre-switch queued save lands in bundle A while held post-commit saves drop without deadlocking or patching bundle B", async (t) => {
  resetState();
  state.networkSettings = { ...state.networkSettings, consent: "accepted" };
  state.bundleRootPath = "/bundle-a";
  state.sourceRootPath = "/bundle-a";
  state.bundleGeneration = 0;
  state.uiMode = "advanced";
  state.activePageID = "settings";
  state.fieldValues = { sample: "old-1" };

  const { persistBundleState, persistSectionExpansion } = await import("../dist/web/src/client/operations-state.js");
  const { loadBundleFromPicker } = await import("../dist/web/src/client/bundle-loading.js");
  const firstSave = Promise.withResolvers();
  const releaseFirstSave = Promise.withResolvers();
  const secondSaveDone = Promise.withResolvers();
  const sectionSaveStarted = Promise.withResolvers();
  const releaseSectionSave = Promise.withResolvers();
  const loadStarted = Promise.withResolvers();
  const releaseLoad = Promise.withResolvers();
  let serverBundle = "/bundle-a";
  let serverGeneration = 0;
  const savedByBundle = { "/bundle-a": {}, "/bundle-b": {} };
  const acceptedGenerations = [];
  let staleRejections = 0;

  let bootstrapSave;

  t.mock.method(globalThis, "fetch", async (url, init) => {
    const body = init?.body ? JSON.parse(init.body) : {};
    if (url === "/api/path/pick") {
      return Response.json({ path: "/bundle-b" });
    }
    if (url === "/api/bundle/load") {
      loadStarted.resolve();
      await releaseLoad.promise;
      serverBundle = body.path;
      serverGeneration += 1;
      return Response.json({ bundleRootPath: serverBundle, bundleGeneration: serverGeneration });
    }
    assert.equal(url, "/api/state/save");
    if (body.state.fieldValues?.sample === "old-1") {
      firstSave.resolve();
      await releaseFirstSave.promise;
    }
    if (body.state.sectionExpansion?.["settings/options"] === true) {
      sectionSaveStarted.resolve();
      await releaseSectionSave.promise;
    }
    // Enforce server-side bundle generation check before applying patch to the current serverBundle.
    if (body.bundleGeneration !== serverGeneration) {
      staleRejections += 1;
      return Response.json({ error: "bundleStateStale", code: "stale_bundle_generation" }, { status: 412 });
    }
    acceptedGenerations.push(body.bundleGeneration);
    Object.assign(savedByBundle[serverBundle], body.state);
    if (body.state.fieldValues?.sample === "old-2") {
      secondSaveDone.resolve();
    }
    return Response.json(savedByBundle[serverBundle]);
  });

  const heldSave = persistBundleState();
  const heldSectionSave = persistSectionExpansion({ "settings/options": true });
  await Promise.all([firstSave.promise, sectionSaveStarted.promise]);
  state.activePageID = "home";
  state.fieldValues = { sample: "old-2" };
  const queuedOldSave = persistBundleState();

  const loadPromise = loadBundleFromPicker(async () => {
    state.bundleRootPath = "/bundle-b";
    state.sourceRootPath = "/bundle-b";
    state.bundleGeneration = serverGeneration;
    state.uiMode = "basic";
    state.activePageID = "overview";
    state.fieldValues = { sample: "new-default" };
    // A save triggered before bootstrap finishes is still suppressed as part of the transition.
    bootstrapSave = persistBundleState();
  });

  // While /api/bundle/load is still preparing bundle B, finishing old-1 lets queued old-2 land in bundle A.
  await loadStarted.promise;
  releaseFirstSave.resolve();
  await Promise.all([heldSave, queuedOldSave, secondSaveDone.promise]);

  // Now commit the switch to bundle B while heldSectionSave is still in flight across commit.
  releaseLoad.resolve();
  await loadPromise;

  // Saves on the replacement bundle proceed immediately even while the old bundle's section save is still held.
  state.fieldValues = { sample: "new-edited" };
  await persistBundleState();

  // Releasing the old bundle's held request after the switch must not throw or patch the new bundle.
  releaseSectionSave.resolve();
  await Promise.all([heldSectionSave, bootstrapSave]);

  assert.equal(staleRejections, 1);
  assert.deepEqual(acceptedGenerations, [0, 0, 1]);
  assert.deepEqual(savedByBundle["/bundle-a"].fieldValues, { sample: "old-2" });
  assert.equal(savedByBundle["/bundle-a"].selectedPageID, "home");
  assert.deepEqual(savedByBundle["/bundle-b"].fieldValues, { sample: "new-edited" });
  assert.equal(savedByBundle["/bundle-b"].selectedPageID, "overview");
  assert.equal(savedByBundle["/bundle-b"].uiMode, "basic");
  assert.equal(savedByBundle["/bundle-b"].sectionExpansion, undefined);
  assert.equal(state.bundleStateStale, false, "local switch commit 412 does not mark external stale banner");
});

test("#2187: Classic state save queue drops edits after a committed switch and preserves them after failure", async (t) => {
  const { persistBundleState, persistSectionExpansion } = await import("../dist/web/src/client/operations-state.js");
  const { loadBundleFromPicker } = await import("../dist/web/src/client/bundle-loading.js");
  let fetch;
  t.mock.method(globalThis, "fetch", (...args) => fetch(...args));

  for (const outcome of ["commit", "failure"]) {
    await exploreSchedules(({ hold }) => {
      resetState();
      state.networkSettings = { ...state.networkSettings, consent: "accepted" };
      state.bundleRootPath = "/bundle-a";
      state.activePageID = "home";
      const firstSent = Promise.withResolvers();
      const secondQueued = Promise.withResolvers();
      const loadStarted = Promise.withResolvers();
      const committedSamples = [];
      const samplesSentAfterCommit = [];
      const savedSections = {};
      let serverGeneration = 0;
      let serverSwitching = false;
      let firstSampleSent = false;
      const rejectedPatches = [];
      let transitionSection;

      fetch = async (url, init) => {
        if (url === "/api/path/pick") return jsonResponse({ path: "/bundle-b" });
        if (url === "/api/bundle/load") {
          serverSwitching = true;
          if (outcome === "failure") transitionSection = persistSectionExpansion({ "settings/options": true });
          loadStarted.resolve();
          await hold(`load:${outcome}`);
          serverSwitching = false;
          if (outcome === "failure") return jsonResponse({ error: "Invalid bundle manifest." }, 400);
          serverGeneration = 1;
          return jsonResponse({ bundleRootPath: "/bundle-b", bundleGeneration: serverGeneration });
        }
        assert.equal(url, "/api/state/save");
        const { state: patch, bundleGeneration } = JSON.parse(init.body);
        const sample = patch.fieldValues?.sample;
        if (serverGeneration === 1) samplesSentAfterCommit.push(sample);
        let rejectedDuringSwitch = serverSwitching;
        if (sample === "old-1" && !firstSampleSent) {
          firstSampleSent = true;
          firstSent.resolve();
          await loadStarted.promise;
          // Admission observes setupContextChanging, even if its 412 reply arrives after failure.
          rejectedDuringSwitch = serverSwitching;
          await hold("old-1:reply");
        }
        if (rejectedDuringSwitch) rejectedPatches.push(patch);
        if (rejectedDuringSwitch || bundleGeneration !== serverGeneration) {
          return jsonResponse({ error: "bundleStateStale", code: "stale_bundle_generation" }, 412);
        }
        if (sample) committedSamples.push(sample);
        Object.assign(savedSections, patch.sectionExpansion);
        return jsonResponse({});
      };
      return {
        operations: {
          save: async () => {
            state.fieldValues = { sample: "old-1" };
            const first = persistBundleState();
            await firstSent.promise;
            state.fieldValues = { sample: "old-2" };
            const second = persistBundleState();
            // Start the switch only once A has an in-flight save and a queued successor.
            secondQueued.resolve();
            await Promise.all([first, second]);
          },
          replace: async () => {
            await secondQueued.promise;
            await loadBundleFromPicker(async () => {
              state.bundleRootPath = "/bundle-b";
              state.bundleGeneration = serverGeneration;
            });
            await transitionSection;
          },
        },
        check(outcomes) {
          for (const { status, reason } of Object.values(outcomes)) assert.equal(status, "fulfilled", reason?.stack);
          assert.deepEqual(samplesSentAfterCommit, [], "queued old state must not be sent after commit, even if the server would reject it");
          assert.ok(rejectedPatches.some((patch) => patch.fieldValues?.sample === "old-1"), "same-generation state save must be refused during replacement");
          if (outcome === "failure") assert.ok(rejectedPatches.some((patch) => patch.sectionExpansion), "section queue must also replay its refused patch");
          assert.deepEqual(committedSamples, outcome === "failure" ? ["old-1", "old-2"] : []);
          assert.deepEqual(savedSections, outcome === "failure" ? { "settings/options": true } : {});
          assert.equal(state.bundleGeneration, outcome === "failure" ? 0 : 1);
          assert.equal(state.bundleRootPath, outcome === "failure" ? "/bundle-a" : "/bundle-b");
        },
      };
    });
  }
});

test("#2187: non-stale state save errors still reject without poisoning later saves", async (t) => {
  resetState();
  const { persistBundleState } = await import("../dist/web/src/client/operations-state.js");
  let attempts = 0;
  t.mock.method(globalThis, "fetch", async () => {
    attempts += 1;
    if (attempts === 1) {
      return Response.json({ error: "Disk full" }, { status: 500 });
    }
    return Response.json({});
  });

  state.fieldValues = { sample: "fails" };
  await assert.rejects(() => persistBundleState(), /Disk full/);
  state.fieldValues = { sample: "recovers" };
  await persistBundleState();
  assert.equal(attempts, 2);
});

test("#2187: failed replacement manifest never pairs old client fields with the new generation", async (t) => {
  const { api } = await import("../dist/web/src/client/api.js");
  const { completeBundleInstall, persistBundleState } = await import("../dist/web/src/client/operations-state.js");
  const { loadBundleFromPicker } = await import("../dist/web/src/client/bundle-loading.js");
  let fetch;
  t.mock.method(globalThis, "fetch", (...args) => fetch(...args));

  await exploreSchedules(({ hold }) => {
    setupBundleAConfigSaveState();
    completeBundleInstall();
    state.fieldValues = { sample: "from-a" };
    const loadingManifest = Promise.withResolvers();
    const writes = [];
    fetch = async (url, init) => {
      if (url === "/api/path/pick") return jsonResponse({ path: "/bundle-b" });
      if (url === "/api/bundle/load") return jsonResponse({ bundleRootPath: "/bundle-b", bundleGeneration: 1 });
      if (url === "/api/manifest") {
        loadingManifest.resolve();
        await hold("manifest:failure");
        return jsonResponse({ error: "Manifest failed" }, 500);
      }
      assert.equal(url, "/api/state/save");
      writes.push(JSON.parse(init.body));
      return jsonResponse({});
    };
    return {
      operations: {
        replace: () => loadBundleFromPicker(async () => {
          await assert.rejects(api("/api/manifest", { bundleGeneration: null }), /Manifest failed/);
          return false;
        }),
        save: async () => {
          await loadingManifest.promise;
          await persistBundleState();
        },
      },
      check(outcomes) {
        for (const { status, reason } of Object.values(outcomes)) assert.equal(status, "fulfilled", reason?.stack);
        assert.equal(state.bundleGeneration, 0, "old fields must retain their original generation");
        assert.equal(state.bundleRootPath, "/bundle-a");
        assert.deepEqual(state.fieldValues, { sample: "from-a" });
        assert.equal(writes.some(({ bundleGeneration }) => bundleGeneration === 1), false);
      },
    };
  });
  completeBundleInstall();
});

for (const outcome of ["failure", "commit"]) {
  test(`#2187: 412 state patches replay in queue order on replacement failure and drop on commit (${outcome})`, async (t) => {
    const { beginBundleSwitch, completeBundleInstall, persistBundleState, persistSectionExpansion } =
      await import("../dist/web/src/client/operations-state.js");
    let fetch;
    t.mock.method(globalThis, "fetch", (...args) => fetch(...args));
    await exploreSchedules(({ hold }) => {
      setupBundleAConfigSaveState();
      completeBundleInstall();
      const switchStarted = Promise.withResolvers();
      const replied = new Set();
      const committed = { fields: [], sections: [] };
      fetch = async (url, init) => {
        assert.equal(url, "/api/state/save");
        const { state: patch, bundleGeneration } = JSON.parse(init.body);
        const queue = patch.fieldValues ? "fields" : "sections";
        if (!replied.has(queue)) {
          replied.add(queue);
          await switchStarted.promise;
          await hold(`${queue}:412`);
          return jsonResponse({ error: "bundleStateStale", code: "stale_bundle_generation" }, 412);
        }
        assert.equal(bundleGeneration, 0);
        committed[queue].push(patch.fieldValues ?? patch.sectionExpansion);
        return jsonResponse({});
      };
      // Both queues already have an in-flight save and a successor when the replacement starts.
      state.fieldValues = { sample: "first" };
      const first = persistBundleState();
      const section = persistSectionExpansion({ "bam/formats": false });
      state.fieldValues = { sample: "second" };
      const second = persistBundleState();
      const nextSection = persistSectionExpansion({ "bam/output": true });
      return {
        operations: {
          fields: () => Promise.all([first, second]),
          sections: () => Promise.all([section, nextSection]),
          replace: async () => {
            const guard = beginBundleSwitch();
            switchStarted.resolve();
            await hold(`replace:${outcome}`);
            if (outcome === "commit") guard.commit();
            guard.finish(outcome === "commit");
          },
        },
        check(outcomes) {
          for (const { status, reason } of Object.values(outcomes)) assert.equal(status, "fulfilled", reason?.stack);
          assert.deepEqual(committed.fields, outcome === "failure" ? [{ sample: "first" }, { sample: "second" }] : []);
          assert.deepEqual(committed.sections, outcome === "failure" ? [{ "bam/formats": false }, { "bam/output": true }] : []);
          assert.equal(state.bundleStateStale, false);
        },
      };
    });
  });
}

test("#2187: delayed config edit and load must not write old fields into a replacement bundle", async (t) => {
  const { loadConfig } = await import("../dist/web/src/client/operations-config.js");
  const { beginBundleSwitch, completeBundleInstall } = await import("../dist/web/src/client/operations-state.js");
  let fetch;
  t.mock.method(globalThis, "fetch", (...args) => fetch(...args));
  await exploreSchedules(({ hold }) => {
    const { refSetting, settingsControl } = setupBundleAConfigSaveState("/a/ref");
    const field = { id: "ref_path", kind: "path" };
    refSetting.field = field.id;
    state.manifest.pages[0].sections[0].controls.push(field);
    completeBundleInstall();
    const writes = [];
    fetch = async (url, init) => {
      if (url === "/api/state/save") {
        writes.push(JSON.parse(init.body));
        return jsonResponse({});
      }
      assert.ok(["/api/config/load", "/api/config/save"].includes(url), url);
      const { path } = JSON.parse(init.body);
      await hold(`${url}:reply`);
      return jsonResponse({ path, values: { ref_path: "/a/loaded" }, keyCount: 1, warnings: [] });
    };
    const onOldBundle = (run) => () => state.bundleGeneration === 0 ? run() : undefined;
    return {
      operations: {
        edit: onOldBundle(() => fieldValueChanged("/a/edited", field)),
        load: onOldBundle(() => loadConfig(settingsControl)),
        replace() {
          const guard = beginBundleSwitch();
          guard.commit();
          state.bundleRootPath = "/bundle-b";
          state.bundleGeneration = 1;
          state.configFilePaths = { settings: "/bundle-b/config.toml" };
          state.configValues = { "settings.ref": "/b/ref" };
          state.fieldValues = { ref_path: "/b/ref" };
          guard.finish();
        },
      },
      check(outcomes) {
        for (const { status, reason } of Object.values(outcomes)) assert.equal(status, "fulfilled", reason?.stack);
        assert.equal(state.configFilePaths.settings, "/bundle-b/config.toml");
        assert.equal(state.configValues["settings.ref"], "/b/ref");
        assert.equal(state.fieldValues.ref_path, "/b/ref");
        assert.equal(writes.some(({ bundleGeneration }) => bundleGeneration === 1), false);
      },
    };
  });
});

test("#2187: checkedOptionsChanged in a replacement bundle does not wait for the old bundle's checkbox save", async (t) => {
  const { checkedOptionsChanged } = await import("../dist/web/src/client/operations-config.js");
  const { beginBundleSwitch, completeBundleInstall } = await import("../dist/web/src/client/operations-state.js");
  let fetch;
  t.mock.method(globalThis, "fetch", (...args) => fetch(...args));

  await exploreSchedules(async ({ hold }) => {
    const flags = { id: "flags", kind: "checkboxGroup", options: [{ id: "fast" }, { id: "strict" }] };
    const { settingsControl } = setupBundleAConfigSaveState("/a/ref", [flags]);
    settingsControl.settings.push({ id: "flags", key: "flags", kind: "text", field: flags.id, value: "" });
    completeBundleInstall();
    const oldSaveStarted = Promise.withResolvers();
    const configSaves = [];
    const stateSaves = [];
    let replacementEditCompleted = false;
    let completedBeforeOldReply;
    fetch = async (url, init) => {
      const body = JSON.parse(init.body);
      if (url === "/api/config/save") {
        configSaves.push([body.path, body.values.flags]);
        if (body.path === "/bundle-a/config.toml") {
          oldSaveStarted.resolve();
          await hold("oldCheckboxSave:reply");
          completedBeforeOldReply = replacementEditCompleted;
        }
        return jsonResponse({ path: body.path, keyCount: 1 });
      }
      assert.equal(url, "/api/state/save");
      stateSaves.push(body.bundleGeneration);
      return jsonResponse({});
    };
    const oldEdit = checkedOptionsChanged(new Set(["fast"]), flags);
    await oldSaveStarted.promise;
    return {
      operations: {
        oldEdit: () => oldEdit,
        async replaceAndEdit() {
          const guard = beginBundleSwitch();
          guard.commit();
          state.bundleRootPath = "/bundle-b";
          state.bundleGeneration = 1;
          state.configFilePaths = { settings: "/bundle-b/config.toml" };
          state.configValues = { "settings.flags": "" };
          state.checkedOptions = {};
          guard.finish();
          await checkedOptionsChanged(new Set(["strict"]), flags);
          replacementEditCompleted = true;
        },
      },
      check(outcomes, trace) {
        for (const { status, reason } of Object.values(outcomes)) assert.equal(status, "fulfilled", reason?.stack);
        assert.deepEqual(configSaves, [["/bundle-a/config.toml", "fast"], ["/bundle-b/config.toml", "strict"]]);
        if (trace.indexOf("replaceAndEdit:start") < trace.indexOf("oldCheckboxSave:reply")) {
          assert.equal(completedBeforeOldReply, true, "bundle B's checkbox edit must complete before bundle A's held save is released");
          assert.deepEqual(stateSaves, [1]);
        }
      },
    };
  });
});

test("#2187: stale path picker, multi-field selection, setup, section expansion, and job deletion continuations are discarded after bundle switch", async (t) => {
  resetState();
  const makeManifest = () => ({
    setup: { steps: [{ id: "install", kind: "setupScript", label: "Install", value: "scripts/install.sh" }] },
    pages: [
      {
        id: "home",
        sections: [
          {
            controls: [
              {
                id: "settings",
                kind: "configEditor",
                label: "Settings",
                configFile: { path: "config.toml" },
                settings: [{ id: "ref", key: "ref_path", kind: "path", field: "ref_path", value: "" }],
              },
              { id: "ref_path", kind: "path", label: "Reference" },
              { id: "sample", kind: "text", label: "Sample" },
            ],
          },
        ],
      },
      { id: "target", sections: [] },
    ],
  });

  state.networkSettings = { ...state.networkSettings, consent: "accepted", detectedCost: "unconstrained" };
  state.manifest = makeManifest();
  state.bundleRootPath = "/bundle-a";
  state.sourceRootPath = "/bundle-a";
  state.bundleGeneration = 0;
  state.activePageID = "home";
  state.configFilePaths = { settings: "/bundle-a/config.toml" };
  state.fieldValues = { ref_path: "/a/ref", sample: "a-initial" };
  state.savedJobHistory = [{ id: "job-a", kind: "success", title: "Old job" }];
  state.checkedJobs = new Set(["saved:job-a"]);

  const { captureBundleToken, persistSectionExpansion } = await import("../dist/web/src/client/operations-state.js");
  const { chooseLocalPath } = await import("../dist/web/src/client/path-picker.js");
  const { deleteCheckedJobs } = await import("../dist/web/src/client/jobs-list.js");
  const { loadBundleFromPicker } = await import("../dist/web/src/client/bundle-loading.js");

  const stalePickerStarted = Promise.withResolvers();
  const releaseStalePicker = Promise.withResolvers();
  const staleSelectionConfigStarted = Promise.withResolvers();
  const releaseStaleSelectionConfig = Promise.withResolvers();
  const staleSetupSettingsStarted = Promise.withResolvers();
  const releaseStaleSetupSettings = Promise.withResolvers();
  let serverGeneration = 0;
  let setupStreamCalled = false;
  const stateSaves = [];

  t.mock.method(globalThis, "fetch", async (url, init) => {
    const body = init?.body ? JSON.parse(init.body) : {};
    if (url === "/api/path/pick") {
      if (body.kind === "bundle") {
        return Response.json({ path: "/bundle-b" });
      }
      stalePickerStarted.resolve();
      await releaseStalePicker.promise;
      return Response.json({ path: "/bundle-a/stale-pick.bam" });
    }
    if (url === "/api/bundle/load") {
      serverGeneration += 1;
      return Response.json({ bundleRootPath: body.path, bundleGeneration: serverGeneration });
    }
    if (url === "/api/config/save") {
      if (body.path === "/bundle-a/config.toml") {
        staleSelectionConfigStarted.resolve();
        await releaseStaleSelectionConfig.promise;
      }
      return Response.json({ path: body.path, keyCount: 1 });
    }
    if (url === "/api/network-settings") {
      staleSetupSettingsStarted.resolve();
      await releaseStaleSetupSettings.promise;
      return setupNetworkSettings();
    }
    if (url === "/api/setup/stream") {
      setupStreamCalled = true;
      return Response.json({ error: "unexpected setup stream" }, { status: 500 });
    }
    assert.equal(url, "/api/state/save");
    stateSaves.push(body);
    return Response.json({});
  });

  const tokenA = captureBundleToken();

  // Start async work on Bundle A across path picker, multi-field selection (+ queued second selection), and setup.
  const stalePick = chooseLocalPath({ id: "bam_path", kind: "path", label: "BAM" }, "");
  const staleSelection1 = runSetFieldsAction({ setFields: { ref_path: "/a/ref-1", sample: "a-1" }, openPage: "target" }, {});
  const staleSelection2 = runSetFieldsAction({ setFields: { sample: "a-2" }, openPage: "target" }, {});
  const staleSetup = runSetup();
  await Promise.all([stalePickerStarted.promise, staleSelectionConfigStarted.promise, staleSetupSettingsStarted.promise]);

  // Switch to Bundle B.
  await loadBundleFromPicker(async () => {
    state.manifest = makeManifest();
    state.bundleRootPath = "/bundle-b";
    state.sourceRootPath = "/bundle-b";
    state.bundleGeneration = serverGeneration;
    state.activePageID = "home";
    state.configFilePaths = { settings: "/bundle-b/config.toml" };
    state.fieldValues = { ref_path: "/b/ref", sample: "b-initial" };
    state.sectionExpansion = { "home/sec": false };
    state.savedJobHistory = [{ id: "job-b", kind: "success", title: "New job" }];
  });

  // Bundle B's own selection update must run immediately without stalling behind Bundle A's held selection save.
  await runSetFieldsAction({ setFields: { sample: "b-updated" } }, {});
  assert.equal(state.fieldValues.sample, "b-updated");
  assert.equal(stateSaves.length, 2);
  assert.ok(stateSaves.every((save) => save.bundleGeneration === 1));

  // Late Bundle A section expansion and job deletion using the pre-switch token must be discarded cleanly.
  await persistSectionExpansion({ "home/sec": true }, tokenA);
  await deleteCheckedJobs(tokenA);
  assert.deepEqual(state.sectionExpansion, { "home/sec": false });
  assert.deepEqual(state.savedJobHistory.map((job) => job.id), ["job-b"]);

  // Release all of Bundle A's in-flight responses and verify Bundle B stays untouched.
  releaseStalePicker.resolve();
  releaseStaleSelectionConfig.resolve();
  releaseStaleSetupSettings.resolve();
  const picked = await stalePick;
  await Promise.all([staleSelection1, staleSelection2, staleSetup]);

  assert.equal(picked, null, "stale path picker result must be discarded after bundle switch");
  assert.equal(setupStreamCalled, false, "stale setup continuation must not start /api/setup/stream on Bundle B");
  assert.equal(state.setupRun, null);
  assert.equal(state.activePageID, "home");
  assert.equal(state.fieldValues.ref_path, "/b/ref");
  assert.equal(state.fieldValues.sample, "b-updated");
  assert.equal(state.configFilePaths.settings, "/bundle-b/config.toml");
  assert.equal(stateSaves.length, 2, "no stale /api/state/save may be enqueued after switching to Bundle B");
});

test("#2187: runAction cannot send an old control while the replacement manifest is pending", async (t) => {
  const { beginBundleSwitch, completeBundleInstall } = await import("../dist/web/src/client/operations-state.js");
  const action = { id: "run", title: "Run", command: { executable: "tool", arguments: [] } };
  const reference = { pageID: "main", sectionID: "run", actionID: "run" };
  let fetch;
  t.mock.method(globalThis, "fetch", (...args) => fetch(...args));

  await exploreSchedules(({ hold }) => {
    setupBundleAConfigSaveState();
    completeBundleInstall();
    const entered = Promise.withResolvers();
    const requests = [];
    fetch = async (url, { headers }) => {
      requests.push({ url, generation: headers["x-wgse-bundle-generation"] });
      const { response, write, close } = setupStreamResponse();
      write({ type: "complete", result: { exitCode: 0, command: "tool" } });
      close();
      return response;
    };
    const run = () => runAction(action, {
      fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: state.bundleRootPath,
    }, reference, { skipExistingCheck: true, prerequisitesChecked: true });
    let installed = false;
    let attemptedAfterInstall;
    return {
      operations: {
        replace: async () => {
          const guard = beginBundleSwitch();
          guard.commit();
          entered.resolve();
          await hold("manifest:install");
          state.bundleRootPath = "/bundle-b";
          state.bundleGeneration = 1;
          installed = true;
          completeBundleInstall();
          guard.finish();
        },
        run: async () => {
          await entered.promise;
          attemptedAfterInstall = installed;
          await run();
        },
      },
      check(outcomes) {
        for (const { status, reason } of Object.values(outcomes)) assert.equal(status, "fulfilled", reason?.stack);
        assert.deepEqual(requests, attemptedAfterInstall ? [{ url: "/api/run/stream", generation: "1" }] : []);
      },
    };
  });
});

test("#2187: bundle switching phase gates config edits, actions, path picks, setup, and jobs until replacement manifest installs", async (t) => {
  resetState();
  const makeManifest = (name) => ({
    displayName: name,
    setup: {
      initialInstallSizeGB: 2,
      steps: [{ id: "install", kind: "setupScript", label: "Install", value: "scripts/install.sh" }],
    },
    pages: [
      {
        id: "main",
        sections: [
          {
            id: "run",
            actions: [
              { id: "run", title: "Run", command: { executable: "tool", arguments: ["{{sample}}"] } },
              { id: "confirm_run", title: "Delete", confirm: { title: "Sure?" }, command: { executable: "rm", arguments: [] } },
              { id: "select_sample", title: "Select", setFields: { sample: "from-a-action" } },
            ],
            controls: [
              {
                id: "settings",
                kind: "configEditor",
                label: "Settings",
                configFile: { path: "config.toml" },
                settings: [{ id: "ref", key: "ref_path", kind: "path", field: "ref_path", value: "" }],
              },
              { id: "ref_path", kind: "path", label: "Reference" },
              { id: "sample", kind: "text", label: "Sample" },
              { id: "flags", kind: "checkboxGroup", label: "Flags", options: [{ id: "fast" }] },
            ],
          },
        ],
      },
    ],
  });

  // Mount a minimal `#app` mock to verify accessible busy/inert state and cleared action invocations.
  const appAttrs = new Map();
  const appEl = {
    inert: false,
    dataset: { state: "ready" },
    setAttribute(name, value) { appAttrs.set(name, String(value)); },
    getAttribute(name) { return appAttrs.get(name) ?? null; },
    removeAttribute(name) { appAttrs.delete(name); },
  };
  const previousQuerySelector = globalThis.document.querySelector;
  globalThis.document.querySelector = (selector) => (selector === "#app" ? appEl : null);
  t.after(() => { globalThis.document.querySelector = previousQuerySelector; });

  const { actionInvocationFor, setActionInvocations } = await import("../dist/web/src/client/action-invocations.js");
  const { api } = await import("../dist/web/src/client/api.js");
  const { loadBundleFromPicker } = await import("../dist/web/src/client/bundle-loading.js");
  const { checkedOptionsChanged, loadConfig, saveConfig } = await import("../dist/web/src/client/operations-config.js");
  const { streamCommand } = await import("../dist/web/src/client/operations-actions.js");
  const { ensureStorageSummary } = await import("../dist/web/src/client/operations-data.js");
  const { deleteCheckedJobs } = await import("../dist/web/src/client/jobs-list.js");
  const {
    captureBundleToken,
    clearBundleSwitchingUI,
    completeBundleInstall,
    isBundleSwitching,
    isBundleTokenCurrent,
    persistBundleState,
    persistSectionExpansion,
  } = await import("../dist/web/src/client/operations-state.js");
  const { chooseLocalPath } = await import("../dist/web/src/client/path-picker.js");

  state.networkSettings = { ...state.networkSettings, consent: "accepted", detectedCost: "unconstrained" };
  state.manifest = makeManifest("Bundle A");
  state.bundleRootPath = "/bundle-a";
  state.sourceRootPath = "/bundle-a";
  state.bundleGeneration = 0;
  state.configFilePaths = { settings: "/bundle-a/config.toml" };
  state.configValues = { "settings.ref": "/a/ref" };
  state.fieldValues = { ref_path: "/a/ref", sample: "a-sample" };
  state.sectionExpansion = { "main/run": false };
  state.savedJobHistory = [{ id: "job-a", kind: "success", title: "Old job" }];
  state.checkedJobs = new Set(["saved:job-a"]);
  const actionRef = { pageID: "main", sectionID: "run", actionID: "run" };
  const runActionSpec = state.manifest.pages[0].sections[0].actions[0];
  const confirmActionSpec = state.manifest.pages[0].sections[0].actions[1];
  const setFieldsActionSpec = state.manifest.pages[0].sections[0].actions[2];
  setActionInvocations(appEl, new Map([["0", { action: runActionSpec, reference: actionRef, context: {} }]]));

  const manifestStarted = Promise.withResolvers();
  const releaseManifest = Promise.withResolvers();
  const requests = [];
  let serverGeneration = 0;

  t.mock.method(globalThis, "fetch", async (url, init) => {
    const body = init?.body ? JSON.parse(init.body) : {};
    requests.push({ url, body, headers: init?.headers ?? {} });
    if (url === "/api/path/pick" && body.kind === "bundle") {
      return Response.json({ path: "/bundle-b" });
    }
    if (url === "/api/bundle/load") {
      serverGeneration += 1;
      return Response.json({ bundleRootPath: body.path, bundleGeneration: serverGeneration });
    }
    if (url === "/api/manifest") {
      manifestStarted.resolve();
      await releaseManifest.promise;
      return Response.json({
        manifest: makeManifest("Bundle B"),
        bundleRootPath: "/bundle-b",
        sourceRootPath: "/bundle-b",
        bundleGeneration: serverGeneration,
      });
    }
    if (url === "/api/datasource") {
      return Response.json({ rows: [{ id: "from-b" }] });
    }
    if (url === "/api/config/save") {
      return Response.json({ path: body.path, keyCount: 1 });
    }
    if (url === "/api/run/stream") {
      const stream = setupStreamResponse();
      stream.write({ type: "start", command: "tool b-sample" });
      stream.write({ type: "complete", result: { exitCode: 0, command: "tool b-sample" } });
      stream.close();
      return stream.response;
    }
    return Response.json({});
  });

  const switchPromise = loadBundleFromPicker(async () => {
    // Mirrors app.ts bootstrap(): fetches replacement /api/manifest before installing B's state.
    const bundle = await api("/api/manifest", { bundleGeneration: null });
    state.manifest = bundle.manifest;
    state.bundleRootPath = bundle.bundleRootPath;
    state.sourceRootPath = bundle.sourceRootPath;
    state.bundleGeneration = bundle.bundleGeneration;
    state.configFilePaths = { settings: "/bundle-b/config.toml" };
    state.configValues = { "settings.ref": "/b/ref" };
    state.fieldValues = { ref_path: "/b/ref", sample: "b-sample" };
    completeBundleInstall();
    // Mirrors render(): kicks off B's own initialization read, then clears switching busy/inert state.
    ensureDataSource("control:lib", { pageID: "main", sectionID: "run", controlID: "lib" }, { fieldValues: {} });
    clearBundleSwitchingUI();
    return true;
  });

  await manifestStarted.promise;

  // We are now in the exact switching window: commit() ran, server is serving B, /api/manifest has not returned yet.
  assert.equal(isBundleSwitching(), true);
  assert.equal(appEl.inert, true);
  assert.equal(appEl.getAttribute("aria-busy"), "true");
  assert.equal(appEl.dataset.bundleSwitching, "true");
  assert.equal(appEl.dataset.state, "switching");
  assert.equal(actionInvocationFor(appEl, "0"), undefined, "old rendered action invocations must be cleared on commit");

  // A token captured during switching must fail isBundleTokenCurrent() even though state still holds A's root/generation.
  const switchingToken = captureBundleToken();
  assert.equal(switchingToken.bundleGeneration, 0);
  assert.equal(switchingToken.bundleRootPath, "/bundle-a");
  assert.equal(isBundleTokenCurrent(switchingToken), false);

  const requestsBeforeWindow = requests.length;
  assert.deepEqual(requests.map((r) => r.url), ["/api/path/pick", "/api/bundle/load", "/api/manifest"]);
  assert.equal(requests[0].headers["x-wgse-bundle-generation"], undefined, "bundle picker omits generation header");
  assert.equal(requests[1].headers["x-wgse-bundle-generation"], undefined, "bundle load omits generation header");
  assert.equal(requests[2].headers["x-wgse-bundle-generation"], undefined, "replacement /api/manifest omits generation header");

  const settingsControl = state.manifest.pages[0].sections[0].controls[0];
  const refControl = state.manifest.pages[0].sections[0].controls[1];
  const flagsControl = state.manifest.pages[0].sections[0].controls[3];
  const contextA = { fieldValues: { sample: "a-sample" }, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle-a" };

  // Attempt config edits, actions, path pick, setup, workspace open, job delete, saves, and background reads during switching.
  await fieldValueChanged("/a/leaked-ref", refControl);
  await configSettingChanged("/a/leaked-setting", settingsControl.settings[0], settingsControl);
  assert.equal(await saveConfig(settingsControl), false);
  await loadConfig(settingsControl);
  await checkedOptionsChanged(new Set(["fast"]), flagsControl);
  await runAction(runActionSpec, contextA, actionRef);
  await runAction(confirmActionSpec, contextA, { ...actionRef, actionID: "confirm_run" });
  await runAction(setFieldsActionSpec, contextA, { ...actionRef, actionID: "select_sample" });
  assert.equal(await streamCommand(runActionSpec, contextA, "/api/run/stream", { action: actionRef, context: contextA }), null);
  assert.equal(await chooseLocalPath({ id: "bam_path", kind: "path" }, ""), null);
  await runSetup();
  await openBundleWorkspace();
  await deleteCheckedJobs();
  await persistBundleState();
  await persistSectionExpansion({ "main/run": true });
  ensureDataSource("control:a", { pageID: "main", sectionID: "run", controlID: "a" }, contextA);
  ensureActionPrecheck("precheck:a", actionRef, contextA);
  ensureStorageSummary("storage:a");
  ensureSetupPreflight();

  assert.equal(requests.length, requestsBeforeWindow, "every bundle-bound operation attempted in the switching window must be refused and not sent");
  assert.equal(state.fieldValues.ref_path, "/a/ref");
  assert.equal(state.fieldValues.sample, "a-sample");
  assert.equal(state.configValues["settings.ref"], "/a/ref");
  assert.equal(state.pendingConfirmation, null);
  assert.deepEqual(state.sectionExpansion, { "main/run": false });

  // Finish loading Bundle B's replacement manifest.
  releaseManifest.resolve();
  await switchPromise;
  await waitUntil(() => state.dataSourcePayloads.has("control:lib"));

  assert.equal(isBundleSwitching(), false);
  assert.equal(isBundleTokenCurrent(switchingToken), false, "tokens captured during switching remain permanently non-current");
  assert.equal(appEl.inert, false);
  assert.equal(appEl.getAttribute("aria-busy"), null);
  assert.equal(appEl.dataset.bundleSwitching, undefined);
  assert.equal(appEl.dataset.state, "ready");

  const initDatasourceReq = requests.find((r) => r.url === "/api/datasource");
  assert.ok(initDatasourceReq, "Bundle B initialization read runs once manifest is installed");
  assert.equal(initDatasourceReq.headers["x-wgse-bundle-generation"], "1");

  // Bundle B's own config edit and action succeed with generation 1.
  const bRefControl = state.manifest.pages[0].sections[0].controls[1];
  const bActionSpec = state.manifest.pages[0].sections[0].actions[0];
  await fieldValueChanged("/b/edited-ref", bRefControl);
  await runAction(bActionSpec, { fieldValues: { sample: "b-sample" }, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle-b" }, actionRef);

  const configSaveReq = requests.find((r) => r.url === "/api/config/save");
  const actionStreamReq = requests.find((r) => r.url === "/api/run/stream");
  assert.ok(configSaveReq);
  assert.equal(configSaveReq.headers["x-wgse-bundle-generation"], "1");
  assert.deepEqual(configSaveReq.body.values, { ref_path: "/b/edited-ref" });
  assert.ok(actionStreamReq);
  assert.equal(actionStreamReq.headers["x-wgse-bundle-generation"], "1");
});

test("#2187: failed manifest load after commit keeps bundle context invalidated while allowing recovery via Load Bundle", async (t) => {
  resetState();
  const appAttrs = new Map();
  const appEl = {
    inert: false,
    dataset: { state: "ready" },
    setAttribute(name, value) { appAttrs.set(name, String(value)); },
    getAttribute(name) { return appAttrs.get(name) ?? null; },
    removeAttribute(name) { appAttrs.delete(name); },
  };
  const previousQuerySelector = globalThis.document.querySelector;
  globalThis.document.querySelector = (selector) => (selector === "#app" ? appEl : null);
  t.after(() => { globalThis.document.querySelector = previousQuerySelector; });

  const { loadBundleFromPicker } = await import("../dist/web/src/client/bundle-loading.js");
  const { captureBundleToken, completeBundleInstall, isBundleSwitching, isBundleTokenCurrent } = await import("../dist/web/src/client/operations-state.js");

  state.networkSettings = { ...state.networkSettings, consent: "accepted" };
  state.bundleRootPath = "/bundle-a";
  state.sourceRootPath = "/bundle-a";
  state.bundleGeneration = 0;
  state.manifest = {
    pages: [{ id: "main", sections: [{ id: "run", controls: [{ id: "sample", kind: "text" }] }] }],
  };

  let pickCount = 0;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    const body = init?.body ? JSON.parse(init.body) : {};
    requests.push({ url, body, headers: init?.headers ?? {} });
    if (url === "/api/path/pick") {
      pickCount += 1;
      return Response.json({ path: pickCount === 1 ? "/bundle-b" : "/bundle-c" });
    }
    if (url === "/api/bundle/load") {
      return Response.json({ bundleRootPath: body.path, bundleGeneration: pickCount });
    }
    return Response.json({});
  });

  // First load commits on server but bootstrap() reports manifest failure (returns false).
  await loadBundleFromPicker(async () => false);

  assert.equal(isBundleSwitching(), false);
  assert.equal(appEl.inert, false, "error screen must remain accessible after failed manifest load");
  assert.equal(isBundleTokenCurrent(captureBundleToken()), false, "bundle context remains invalidated until a replacement manifest installs");

  const countAfterFailure = requests.length;
  await fieldValueChanged("stale-after-error", { id: "sample", kind: "text" });
  await runAction(
    { id: "run", title: "Run", command: { executable: "tool", arguments: [] } },
    { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle-a" },
    { pageID: "main", sectionID: "run", actionID: "run" },
  );
  assert.equal(requests.length, countAfterFailure, "stale operations stay refused after a failed manifest load");

  // User recovers by loading Bundle C via Load Bundle.
  await loadBundleFromPicker(async () => {
    state.bundleRootPath = "/bundle-c";
    state.sourceRootPath = "/bundle-c";
    state.bundleGeneration = 2;
    completeBundleInstall();
    return true;
  });
  assert.equal(isBundleTokenCurrent(captureBundleToken()), true, "recovery bundle load restores a valid bundle context");
});

test("#2187: external generation change flags stale bundle notice and maps bundleStateStale across all 4 locales", async (t) => {
  resetState();
  state.bundleRootPath = "/bundle-a";
  state.bundleGeneration = 0;
  state.fieldValues = { sample: "tab-a" };

  const { persistBundleState, completeBundleInstall } = await import("../dist/web/src/client/operations-state.js");
  const { setRender } = await import("../dist/web/src/client/rerender.js");
  const { errorMessage } = await import("../dist/web/src/client/model.js");
  const { localizationLabels, parseTomlStrings } = await import("../dist/shared/localization.js");

  let renders = 0;
  setRender(() => { renders += 1; });
  t.after(() => setRender(() => {}));

  t.mock.method(globalThis, "fetch", async (url) => {
    assert.equal(url, "/api/state/save");
    return Response.json({ error: "bundleStateStale", code: "stale_bundle_generation" }, { status: 412 });
  });

  await persistBundleState();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(state.bundleStateStale, true);
  assert.equal(renders, 1);

  // Subsequent 412s do not spam redundant re-renders.
  await persistBundleState();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(renders, 1);

  // Verify bundleStateStale is localized in all 4 shipped locales.
  const locales = ["en", "de", "fr", "pt-BR"];
  const rawCatalogs = await Promise.all(
    locales.map((locale) => readFile(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url), "utf8")),
  );
  for (const [index, locale] of locales.entries()) {
    const labels = localizationLabels(parseTomlStrings(rawCatalogs[index]));
    state.labels = labels;
    const translated = errorMessage("bundleStateStale");
    assert.notEqual(translated, "bundleStateStale", `${locale} must translate bundleStateStale`);
    assert.ok(translated.length > 10, `${locale} bundleStateStale must be a user-facing message`);
  }

  completeBundleInstall();
  assert.equal(state.bundleStateStale, false);
});

test("#2187: switching UI updates outside status region and preserves pre-existing overlay inert on pre-commit failure", async (t) => {
  resetState();
  const appAttrs = new Map();
  const appEl = {
    inert: true,
    dataset: { state: "ready" },
    setAttribute(name, value) { appAttrs.set(name, String(value)); },
    getAttribute(name) { return appAttrs.get(name) ?? null; },
    removeAttribute(name) { appAttrs.delete(name); },
  };
  const statusEl = { textContent: "" };
  const previousQuerySelector = globalThis.document.querySelector;
  globalThis.document.querySelector = (selector) => {
    if (selector === "#app") return appEl;
    if (selector === "#bundle-switch-status") return statusEl;
    return null;
  };
  t.after(() => { globalThis.document.querySelector = previousQuerySelector; });

  const { beginBundleSwitch } = await import("../dist/web/src/client/operations-state.js");

  // Pre-commit failure while an overlay already holds #app inert: inert must stay true after finish().
  const failedGuard = beginBundleSwitch();
  assert.equal(appEl.inert, true);
  assert.equal(appEl.dataset.bundleSwitching, "true");
  assert.match(statusEl.textContent, /Loading bundle/);
  failedGuard.finish(false);
  assert.equal(appEl.inert, true, "pre-existing overlay inert must be restored on pre-commit failure");
  assert.equal(appEl.dataset.bundleSwitching, undefined);
  assert.equal(statusEl.textContent, "");

  // Post-commit switch closes old-bundle overlays, so finish(true) clears inert even if an overlay was open before.
  const committedGuard = beginBundleSwitch();
  assert.match(statusEl.textContent, /Loading bundle/);
  committedGuard.commit();
  committedGuard.finish(true);
  assert.equal(appEl.inert, false, "post-commit finish must not restore a closed overlay's inert");
  assert.equal(statusEl.textContent, "");
});

test("#2187: apiStream sends x-wgse-bundle-generation from captured token, not live state", async (t) => {
  resetState();
  state.bundleGeneration = 0;

  const { apiStream } = await import("../dist/web/src/client/api.js");
  const { captureBundleToken } = await import("../dist/web/src/client/operations-state.js");

  const captured = captureBundleToken();
  // Advance live state before issuing the request; captured token still pins generation 0.
  state.bundleGeneration = 3;

  const seenHeaders = [];
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    seenHeaders.push(init?.headers ?? {});
    const encoder = new TextEncoder();
    const body = new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode(`${JSON.stringify({ type: "complete", result: { exitCode: 0 } })}\n`));
        controller.close();
      },
    });
    return new Response(body, { status: 200, headers: { "content-type": "application/x-ndjson" } });
  });

  await apiStream("/api/run/stream", { action: {} }, () => {}, {
    label: "Test stream",
    bundleGeneration: captured.bundleGeneration,
  });
  await apiStream("/api/run/stream", { action: {} }, () => {}, {
    label: "Exempt stream",
  });

  assert.equal(seenHeaders[0]["x-wgse-bundle-generation"], "0");
  assert.equal(seenHeaders[1]["x-wgse-bundle-generation"], undefined);
});

function setupBundleAConfigSaveState(refValue = "/a/ref-edited", extraControls = []) {
  resetState();
  state.networkSettings = { ...state.networkSettings, consent: "accepted" };
  state.bundleRootPath = "/bundle-a";
  state.sourceRootPath = "/bundle-a";
  state.bundleGeneration = 0;
  state.labels = {
    ...state.labels,
    configSavedFormat: "Saved %{count} settings to %{path}",
    configSaveErrorFormat: "Could not save %{label}: %{error}",
  };
  const refSetting = { id: "ref", key: "ref_path", kind: "path", value: "" };
  const settingsControl = {
    id: "settings",
    kind: "configEditor",
    label: "Settings",
    configFile: { path: "config.toml" },
    settings: [refSetting],
  };
  state.manifest = { pages: [{ id: "settings", sections: [{ controls: [settingsControl, ...extraControls] }] }] };
  state.configFilePaths = { settings: "/bundle-a/config.toml" };
  state.configValues = { "settings.ref": refValue };
  return { refSetting, settingsControl };
}

/**
 * Races two captured saves of one config target against a bundle switch that fails or commits. The
 * fake server answers 412 while the switch is in flight or for an old generation. Each save reply, the
 * switch reply and the replacement's bootstrap are held, so every ordering of them is explored.
 */
function configSaveSwitchScenario(switchOutcome, setFetch) {
  return async ({ hold }) => {
    const { refSetting, settingsControl } = setupBundleAConfigSaveState();
    const server = { bundle: "/bundle-a", generation: 0, switching: false, requests: [], committed: [] };
    setFetch(async (url, init) => {
      const body = init?.body ? JSON.parse(init.body) : {};
      if (url === "/api/path/pick") return jsonResponse({ path: "/bundle-b" });
      if (url === "/api/bundle/load") {
        server.switching = true;
        await hold("load:reply");
        server.switching = false;
        if (switchOutcome === "fails") return jsonResponse({ error: "Bundle load failed." }, 500);
        server.bundle = body.path;
        server.generation += 1;
        return jsonResponse({ bundleRootPath: server.bundle, bundleGeneration: server.generation });
      }
      assert.equal(url, "/api/config/save");
      const generation = init?.headers?.["x-wgse-bundle-generation"];
      server.requests.push({ path: body.path, value: body.values.ref_path, generation });
      const stale = server.switching || Number(generation) !== server.generation;
      if (!stale) server.committed.push({ bundle: server.bundle, path: body.path, value: body.values.ref_path });
      await hold(`save ${body.values.ref_path}:reply`);
      return stale
        ? jsonResponse({ error: "bundleStateStale", code: "stale_bundle_generation" }, 412)
        : jsonResponse({ path: body.path, keyCount: Object.keys(body.values).length });
    });
    const captured = [];
    // Each save captures its own value and (for a failed switch) path, then mutates live state so a replay must resend the capture.
    const save = (value) => () => {
      captured.push(value);
      state.configValues["settings.ref"] = value;
      if (switchOutcome === "fails") state.configFilePaths[settingsControl.id] = "/bundle-a/config.toml";
      const saving = saveConfig(settingsControl, true, [refSetting]);
      state.configValues["settings.ref"] = "/a/unsaved";
      if (switchOutcome === "fails") state.configFilePaths[settingsControl.id] = "/bundle-a/other.toml";
      return saving;
    };
    return {
      operations: {
        saveX: save("/a/x"),
        saveY: save("/a/y"),
        switchBundle: () => loadBundleFromPicker(async () => {
          await hold("bootstrap");
          state.bundleRootPath = "/bundle-b";
          state.sourceRootPath = "/bundle-b";
          state.bundleGeneration = server.generation;
          state.configFilePaths = { settings: "/bundle-b/config.toml" };
          state.configValues = { "settings.ref": "/b/ref" };
        }),
      },
      check(outcomes) {
        for (const [name, outcome] of Object.entries(outcomes)) {
          assert.equal(outcome.status, "fulfilled", `${name} rejected: ${outcome.reason?.message}`);
        }
        assert.equal(state.bundleStateStale, false, "a local switch's 412 must not show the external stale banner");
        assert.equal(state.terminalEntries.some((entry) => /Could not save/.test(entry.title)), false);
        const bundlePaths = { 0: "/bundle-a/config.toml", 1: "/bundle-b/config.toml" };
        for (const request of server.requests) {
          assert.equal(request.path, bundlePaths[request.generation], "a save must send the path captured with its generation");
          assert.ok(captured.includes(request.value), `sent the uncaptured value ${request.value}`);
        }
        for (const entry of server.committed) assert.ok(entry.path.startsWith(`${entry.bundle}/`), `committed ${entry.path} into ${entry.bundle}`);
        const order = server.committed.filter(({ bundle }) => bundle === "/bundle-a").map(({ value }) => captured.indexOf(value));
        assert.deepEqual(order, [...order].sort(), "an older save must never be committed after a newer one");
        if (switchOutcome === "fails") {
          for (const [name, value] of [["saveX", "/a/x"], ["saveY", "/a/y"]]) {
            assert.equal(outcomes[name].value, true, `${name} must return true when the bundle switch fails`);
            assert.ok(
              server.committed.some((entry) => entry.value === value && entry.path === "/bundle-a/config.toml"),
              `${name} never committed ${value} to /bundle-a/config.toml`,
            );
          }
          assert.equal(state.configFilePaths.settings, "/bundle-a/config.toml");
        } else {
          assert.equal(state.bundleRootPath, "/bundle-b");
          assert.equal(state.configFilePaths.settings, "/bundle-b/config.toml", "a stale save must not write bundle A's path into B");
          assert.equal(
            state.terminalEntries.some((entry) => /Saved \d+ settings to \/bundle-a\//.test(`${entry.title} ${entry.body ?? ""}`)),
            false,
            "a stale bundle A save must not report success after the switch commits",
          );
        }
      },
    };
  };
}

for (const switchOutcome of ["fails", "commits"]) {
  test(`#2237: every ordering of two config saves and a bundle switch that ${switchOutcome} keeps the newest edit in the right bundle`, async (t) => {
    let handleFetch;
    t.mock.method(globalThis, "fetch", (url, init) => handleFetch(url, init));
    const scenario = configSaveSwitchScenario(switchOutcome, (handler) => { handleFetch = handler; });
    assert.ok(await exploreSchedules(scenario, { sameTick: true }) > 1);
  });
}

test("#2237: a save for another config target does not queue behind a held save", async (t) => {
  const otherSetting = { id: "out", key: "out_dir", kind: "path", value: "" };
  const otherControl = { id: "other_settings", kind: "configEditor", label: "Other", configFile: { path: "other.toml" }, settings: [otherSetting] };
  const { refSetting, settingsControl } = setupBundleAConfigSaveState("/a/ref", [otherControl]);
  state.configFilePaths.other_settings = "/bundle-a/other.toml";
  const { saveConfig } = await import("../dist/web/src/client/operations-config.js");
  const releaseSettings = Promise.withResolvers();
  t.after(() => releaseSettings.resolve());
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    const body = JSON.parse(init.body);
    if (body.controlID === "settings") await releaseSettings.promise;
    return Response.json({ path: body.path, keyCount: 1 });
  });
  const held = saveConfig(settingsControl, false, [refSetting]);
  let otherSaved;
  void saveConfig(otherControl, false, [otherSetting]).then((saved) => { otherSaved = saved; });
  await new Promise(setImmediate);
  assert.equal(otherSaved, true);
  releaseSettings.resolve();
  assert.equal(await held, true);
});

test("#2237: unexpected stale-generation 412 on precheck, config load, config save, action requests, and readStream flags the reload banner", async (t) => {
  const { loadConfig, saveConfig } = await import("../dist/web/src/client/operations-config.js");
  const { completeBundleInstall } = await import("../dist/web/src/client/operations-state.js");
  const { checkExistingOutput } = await import("../dist/web/src/client/operations-already-run.js");
  const { scheduleRender, setRender } = await import("../dist/web/src/client/rerender.js");

  const refSetting = { id: "ref", key: "ref_path", kind: "path", value: "" };
  const settingsControl = {
    id: "settings",
    kind: "configEditor",
    label: "Settings",
    configFile: { path: "config.toml" },
    settings: [refSetting],
  };
  const actionSpec = { id: "run", title: "Run tool", command: { executable: "tool", arguments: [] } };
  const actionRef = { pageID: "main", sectionID: "run", actionID: "run" };
  const context = { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle-a" };

  const scenarios = [
    {
      name: "/api/precheck",
      expectedUrl: "/api/precheck",
      run: async () => {
        ensureActionPrecheck("precheck:stale", actionRef, context);
        for (let turn = 0; turn < 10 && state.loadingActionPrechecks.has("precheck:stale"); turn++) {
          await new Promise(setImmediate);
        }
        assert.equal(state.loadingActionPrechecks.has("precheck:stale"), false);
      },
    },
    {
      name: "/api/config/load",
      expectedUrl: "/api/config/load",
      run: () => loadConfig(settingsControl),
    },
    {
      name: "/api/config/save",
      expectedUrl: "/api/config/save",
      run: async () => {
        await assert.rejects(() => saveConfig(settingsControl, false, [refSetting]), /bundleStateStale|Unrelated error/);
      },
    },
    {
      name: "action request (/api/existing-output)",
      expectedUrl: "/api/existing-output",
      run: () => checkExistingOutput(context, actionRef),
    },
    {
      name: "readStream (/api/run/stream)",
      expectedUrl: "/api/run/stream",
      run: () => runAction(actionSpec, context, actionRef, { skipExistingCheck: true, prerequisitesChecked: true }),
    },
  ];

  // Flush a frame left by an earlier test, then drive this test's frames without sleeps.
  await new Promise((resolve) => scheduleRender(resolve));
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.after(() => setRender(() => {}));
  let fetch;
  t.mock.method(globalThis, "fetch", (...args) => fetch(...args));
  for (const scenario of scenarios) {
    await exploreSchedules(({ hold }) => {
      resetState();
      completeBundleInstall();
      state.bundleRootPath = "/bundle-a";
      state.bundleGeneration = 0;
      state.configFilePaths = { settings: "/bundle-a/config.toml" };
      state.configValues = { "settings.ref": "/a/ref" };
      state.labels = {
        ...state.labels,
        configLoadErrorFormat: "Could not load %{label}: %{error}",
        configSaveErrorFormat: "Could not save %{label}: %{error}",
      };
      let renders = 0;
      let hits = 0;
      let serverGeneration = 0;
      let stale;
      setRender(() => { if (state.bundleStateStale) renders += 1; });
      fetch = async (url, { headers }) => {
        assert.equal(url, scenario.expectedUrl);
        hits += 1;
        const requested = Number(headers["x-wgse-bundle-generation"]);
        await hold("request:reply");
        stale = requested !== serverGeneration;
        return stale
          ? jsonResponse({ error: "bundleStateStale", code: "stale_bundle_generation" }, 412)
          : jsonResponse({ error: "Unrelated error" }, 500);
      };
      return {
        operations: { request: scenario.run, externalSwitch: () => { serverGeneration = 1; } },
        check(outcomes) {
          assert.equal(outcomes.request.status, "fulfilled", outcomes.request.reason?.stack);
          t.mock.timers.tick(0);
          assert.equal(hits, 1, `${scenario.name} should make one request without looping`);
          assert.equal(state.bundleStateStale, stale, `${scenario.name} must flag the banner only for a stale generation`);
          assert.equal(renders > 0, stale, `${scenario.name} must render the banner for a stale generation`);
        },
      };
    });
  }
});

test("#2237: 412 during a local bundle switch or non-412 errors on precheck/config load/readStream do not flag state.bundleStateStale", async (t) => {
  resetState();
  const { loadConfig } = await import("../dist/web/src/client/operations-config.js");
  const { beginBundleSwitch, completeBundleInstall } = await import("../dist/web/src/client/operations-state.js");
  const settingsControl = {
    id: "settings",
    kind: "configEditor",
    label: "Settings",
    configFile: { path: "config.toml" },
    settings: [{ id: "ref", key: "ref_path", kind: "path", value: "" }],
  };
  const actionSpec = { id: "run", title: "Run tool", command: { executable: "tool", arguments: [] } };
  const actionRef = { pageID: "main", sectionID: "run", actionID: "run" };
  const context = { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle-a" };

  completeBundleInstall();
  state.bundleRootPath = "/bundle-a";
  state.bundleGeneration = 0;

  // 1) 412 arriving after a local switch fails must not show the external reload banner.
  const precheckStarted = Promise.withResolvers();
  const releasePrecheck = Promise.withResolvers();
  const streamStarted = Promise.withResolvers();
  const releaseStream = Promise.withResolvers();
  const mockFetch = t.mock.method(globalThis, "fetch", async (url) => {
    if (url === "/api/precheck") {
      precheckStarted.resolve();
      await releasePrecheck.promise;
      return Response.json({ error: "bundleStateStale", code: "stale_bundle_generation" }, { status: 412 });
    }
    if (url === "/api/run/stream") {
      streamStarted.resolve();
      await releaseStream.promise;
      return Response.json({ error: "bundleStateStale", code: "stale_bundle_generation" }, { status: 412 });
    }
    return Response.json({ error: "Server error" }, { status: 500 });
  });

  ensureActionPrecheck("precheck:switch", actionRef, context);
  const streamRun = runAction(actionSpec, context, actionRef, { skipExistingCheck: true, prerequisitesChecked: true });
  await Promise.all([precheckStarted.promise, streamStarted.promise]);

  const guard = beginBundleSwitch();
  guard.finish(false);

  releasePrecheck.resolve();
  releaseStream.resolve();
  await waitUntil(() => !state.loadingActionPrechecks.has("precheck:switch"));
  await streamRun;
  assert.equal(state.bundleStateStale, false, "412 caused by a local failed switch must not flag stale banner");

  // 2) Ordinary HTTP 500 errors must not flag state.bundleStateStale.
  await loadConfig(settingsControl);
  assert.equal(state.bundleStateStale, false, "non-412 error must not flag stale banner");
  mockFetch.mock.restore();
});

test("Settings numeric dropdowns select the loaded number without converting stored values", () => {
  resetState();
  const control = { id: "settings" };
  const setting = {
    id: "workers", kind: "dropdown", label: "Workers", value: 4,
    options: [{ id: "4", title: "Four" }, { id: "8", title: "Eight" }],
  };
  state.configValues = { "settings.workers": 8 };
  const html = renderConfigSetting(control, setting, {});
  assert.match(html, /value="8"\s+selected/);
  assert.doesNotMatch(html, /value="4"\s+selected/);
  assert.equal(state.configValues["settings.workers"], 8);
  state.fieldValues.workers = 8;
  const boundDropdown = renderDropdownControl({ id: "workers", label: "Workers", options: setting.options });
  assert.match(boundDropdown, /value="8"\s+selected/);
  assert.equal(state.fieldValues.workers, 8);
});

test("#1727 Settings advises on cloud storage without disabling the folder choice", () => {
  resetState();
  state.labels.cloudWorkloadAdvice = "Choose a local SSD.";
  state.usersWorkspacePath = "/Users/alex/Library/Mobile Documents/com~apple~CloudDocs";
  const control = { id: "settings" };
  const setting = { id: "temp", key: "temp_directory", kind: "path", label: "Temporary Directory" };
  state.configValues["settings.temp"] = "{{usersWorkspace}}/scratch";
  assert.match(renderConfigSetting(control, setting, {}), /aria-describedby="setting-settings-temp-storage-advisory"/);
  assert.match(renderConfigSetting(control, setting, {}), /data-storage-advisory[^>]*>Choose a local SSD/);
  state.configValues["settings.temp"] = "/Users/alex/Dropbox backup/scratch";
  assert.doesNotMatch(renderConfigSetting(control, setting, {}), /data-storage-advisory/);
  state.cloudStorageAliases = { home: "/Users/alex", folders: ["/Users/alex/Desktop"] };
  state.configValues["settings.temp"] = "~/Desktop/scratch";
  assert.match(renderConfigSetting(control, setting, {}), /data-storage-advisory[^>]*>Choose a local SSD/);

  state.workspaceMove = {
    folder: "C:\\Users\\alex\\OneDrive - Lab\\scratch",
    setting: { controlID: control.id, key: setting.key, from: "/current" },
    running: false,
    percent: 0,
  };
  const dialog = renderSettingFolderMoveDialog();
  assert.match(dialog, /data-storage-advisory[^>]*>Choose a local SSD/);
  assert.match(dialog, /data-workspace-location-setting-only>/);
});

test("#1727 moving the entire workspace to synced storage shows advice before confirming", () => {
  resetState();
  state.labels.cloudWorkloadAdvice = "Choose a local SSD.";
  state.workspaceLocation = { workspaceRoot: "/current", defaultRoot: "/default", usingDefault: false };
  state.workspaceMove = { folder: "/Users/alex/Dropbox/wgs", running: false, percent: 0 };
  const rows = renderWorkspaceLocationRows();
  assert.match(rows, /data-storage-advisory[^>]*>Choose a local SSD/);
  assert.match(rows, /data-workspace-location-confirm>/);
});

test("#1922 shows the old folder before reloading after a move with leftover files", async (t) => {
  resetState();
  state.workspaceMove = { folder: "/new", running: false, percent: 0 };
  state.labels.workspaceLocationMoveTitle = "Move";
  state.labels.workspaceLocationRemainingSourceFormat = "Check %{path} for changed files.";
  state.labels.prerequisitesContinueButtonTitle = "Continue";
  let reloaded = false;
  const previousWindow = globalThis.window;
  globalThis.window = { ...previousWindow, location: { reload() { reloaded = true; } } };
  t.after(() => { globalThis.window = previousWindow; });
  t.mock.method(globalThis, "fetch", async () =>
    new Response('{"type":"complete","remainingSource":"/old<&>"}\n'));
  let confirm;
  bindWorkspaceLocationDialog({
    querySelector: () => null,
    querySelectorAll: (selector) => selector === "[data-workspace-location-confirm]"
      ? [{ addEventListener: (_type, callback) => { confirm = callback; } }]
      : [],
  });

  const pending = confirm();
  askToMoveSettingFolder("paths", "reference_library", "/library", "/new-library", () => {});
  await pending;
  assert.equal(reloaded, false);
  const modal = renderSettingFolderMoveDialog();
  assert.match(modal, /Check \/old&lt;&amp;&gt; for changed files/);
  assert.match(modal, /data-workspace-location-confirm>Continue/);
  await confirm();
  assert.equal(reloaded, true);
});

async function waitUntil(predicate) {
  for (let attempt = 0; attempt < 50; attempt += 1) {
    if (predicate()) {
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  throw new Error("Timed out waiting for condition.");
}

function setupStreamResponse() {
  const encoder = new TextEncoder();
  let controller;
  const body = new ReadableStream({
    start(streamController) {
      controller = streamController;
    },
  });
  return {
    response: new Response(body, {
      status: 200,
      headers: { "content-type": "application/x-ndjson" },
    }),
    write(event) {
      controller.enqueue(encoder.encode(`${JSON.stringify(event)}\n`));
    },
    writeRaw(text) {
      controller.enqueue(encoder.encode(text));
    },
    close() {
      controller.close();
    },
    error(error) {
      controller.error(error);
    },
  };
}

test("#1715 renders readable fallback icons and styles the default play button", () => {
  resetState();
  assert.match(renderInlineError("Could not load"), />⚠</);
  assert.match(renderIconTitle("Example"), />•</);
  const html = renderActions([{ id: "run", title: "Run" }], {}, { pageID: "page" });
  assert.match(html, /class="emoji-icon play-icon">▶</);
});

test("#1715 a field edit discards old prechecks even if their response arrives later", async (t) => {
  resetState();
  const requests = [];
  t.mock.method(globalThis, "fetch", (path, options) => {
    if (path === "/api/state/save") return Promise.resolve(Response.json({}));
    assert.equal(path, "/api/precheck");
    const { promise, resolve } = Promise.withResolvers();
    requests.push({ signal: options.signal, resolve });
    return promise;
  });
  const reference = { pageID: "main", actionID: "run" };
  ensureActionPrecheck("before", reference, { fieldValues: { input: "old.bam" } });
  await fieldValueChanged("new.bam", { id: "input" });
  assert.equal(requests[0].signal.aborted, true);
  requests[0].resolve(Response.json({ severity: "warning", message: "Old disk warning" }));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(ensureActionPrecheck("before", reference, {}), null);
  requests[1].resolve(Response.json({ severity: "info", message: "Current result" }));
  await waitUntil(() => ensureActionPrecheck("before", reference, {})?.message === "Current result");
  beginActionPrecheckRender();
  endActionPrecheckRender();
  assert.equal(ensureActionPrecheck("before", reference, {}), null, "A result from a page no longer displayed isn't retained");
  requests[2].resolve(Response.json({}));
});

test("#1715 setup replaces an in-flight datasource load instead of leaving it stuck", async (t) => {
  resetState();
  const old = Promise.withResolvers();
  const stream = setupStreamResponse();
  let loads = 0;
  t.mock.method(globalThis, "fetch", (path) => {
    if (path === "/api/network-settings") return setupNetworkSettings();
    if (path === "/api/state/save") return Promise.resolve(Response.json({}));
    if (path === "/api/setup/stream") return Promise.resolve(stream.response);
    assert.equal(path, "/api/datasource");
    return ++loads === 1 ? old.promise : Promise.resolve(Response.json({ options: [{ id: "new" }] }));
  });
  const key = "control:test";
  ensureDataSource(key, {}, {});
  const setup = runSetup();
  await waitUntil(() => state.setupRun?.status === "running");
  stream.write({ type: "complete", result: { status: "success", results: [] } });
  stream.close();
  await setup;
  ensureDataSource(key, {}, {});
  old.resolve(Response.json({ options: [{ id: "old" }] }));
  await waitUntil(() => state.fieldValues.test === "new");
  assert.equal(loads, 2);
});

test("#1715 a setup preflight from the previous bundle cannot replace a current result", async (t) => {
  resetState();
  state.manifest.setup.initialInstallSizeGB = 6;
  const replies = [];
  t.mock.method(globalThis, "fetch", (path) => {
    assert.equal(path, "/api/precheck");
    const reply = Promise.withResolvers();
    replies.push(reply);
    return reply.promise;
  });
  ensureSetupPreflight();
  const unblock = blockSetupDuringContextChange();
  unblock();
  ensureSetupPreflight();
  replies[1].resolve(Response.json({ severity: "info", message: "Disk space available" }));
  await waitUntil(() => ensureSetupPreflight()?.severity === "info");
  replies[0].resolve(Response.json({ severity: "warning", message: "Not enough space in the previous bundle" }));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(ensureSetupPreflight()?.severity, "info");
});

test("streams setup output into a selectable setup terminal tab", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const requests = [];
  const stream = setupStreamResponse();
  globalThis.fetch = (path, options) => {
    if (path === "/api/network-settings") return setupNetworkSettings();
    requests.push({ path, options });
    if (path === "/api/state/save") {
      return Promise.resolve(new Response("{}", { status: 200, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(stream.response);
  };

  try {
    const setupPromise = runSetup();
    await waitUntil(() => requests.length === 1);

    assert.equal(requests[0].path, "/api/setup/stream");
    assert.equal(requests[0].options.method, "POST");
    assert.equal(requests[0].options.headers["content-type"], "application/json");
    assert.equal(JSON.parse(requests[0].options.body).locale, "");
    assert.equal(state.terminalEntries.length, 2);
    assert.equal(state.terminalEntries[0].kind, "main");
    assert.equal(state.terminalEntries[0].body, "");
    assert.equal(state.terminalEntries[1].title, "Setup");
    assert.equal(state.activeTerminalID, state.terminalEntries[1].id);
    assert.match(state.terminalEntries[1].body, /Running setup/);
    assert.doesNotMatch(state.terminalEntries[0].body, /Install tool/);

    stream.write({
      type: "step-start",
      step: {
        id: "install",
        label: "Install tool",
        kind: "setupScript",
        command: "/bin/sh /bundle/scripts/install.sh",
      },
    });
    await waitUntil(() => /==> Install tool/.test(state.terminalEntries[1].body));

    assert.match(state.terminalEntries[1].body, /==> Install tool/);
    assert.match(state.terminalEntries[1].body, /\$ \/bin\/sh \/bundle\/scripts\/install\.sh/);

    stream.write({ type: "output", id: "install", stream: "stdout", text: "installed\n" });
    await waitUntil(() => /installed/.test(state.terminalEntries[1].body));

    stream.write({
      type: "step-complete",
      result: {
        id: "install",
        label: "Install tool",
        kind: "setupScript",
        command: "/bin/sh /bundle/scripts/install.sh",
        exitCode: 0,
        stdout: "installed",
        stderr: "",
        status: "ok",
      },
    });
    await waitUntil(() => /\[ok\] Install tool/.test(state.terminalEntries[1].body));

    assert.match(state.terminalEntries[1].body, /installed/);
    assert.match(state.terminalEntries[1].body, /\[ok\] Install tool/);

    stream.write({
      type: "step-start",
      step: {
        id: "check",
        label: "Check deps",
        kind: "pixiRun",
        command: "/usr/bin/env pixi run wgsextract tools check",
      },
    });
    await waitUntil(() => /==> Check deps/.test(state.terminalEntries[1].body));

    assert.match(state.terminalEntries[1].body, /==> Check deps/);

    stream.write({ type: "output", id: "check", stream: "stdout", text: "deps ok\n" });
    stream.write({
      type: "step-complete",
      result: {
        id: "check",
        label: "Check deps",
        kind: "pixiRun",
        command: "/usr/bin/env pixi run wgsextract tools check",
        exitCode: 0,
        stdout: "deps ok",
        stderr: "",
        status: "ok",
      },
    });
    stream.write({
      type: "complete",
      result: {
        status: "ok",
        results: [
          { id: "install", label: "Install tool", status: "ok", exitCode: 0 },
          { id: "check", label: "Check deps", status: "ok", exitCode: 0 },
        ],
      },
    });
    stream.close();
    await setupPromise;

    assert.equal(state.setupRun.status, "ok");
    const saveRequest = requests.find((request) => request.path === "/api/state/save");
    assert.ok(saveRequest);
    assert.equal(JSON.parse(saveRequest.options.body).state.setupRun.status, "ok");
    assert.equal(state.terminalEntries[1].kind, "success");
    assert.match(state.terminalEntries[1].body, /deps ok/);
    assert.match(state.terminalEntries[1].body, /\[ok\] Check deps/);
    assert.doesNotMatch(state.terminalEntries[0].body, /deps ok/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("setup warning completion is not marked as an error tab", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const requests = [];
  const stream = setupStreamResponse();
  globalThis.fetch = (path, options) => {
    if (path === "/api/network-settings") return setupNetworkSettings();
    requests.push({ path, options });
    if (path === "/api/state/save") {
      return Promise.resolve(new Response("{}", { status: 200, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(stream.response);
  };

  try {
    const setupPromise = runSetup();
    await waitUntil(() => requests.length === 1);

    stream.write({
      type: "complete",
      result: {
        status: "warning",
        results: [
          { id: "install", label: "Install tool", status: "ok", exitCode: 0 },
          { id: "check", label: "Check deps", status: "warning", exitCode: 1 },
        ],
      },
    });
    stream.close();
    await setupPromise;

    assert.equal(state.setupRun.status, "warning");
    // Review regression: a setup that finished with warnings showed as Succeeded in the Jobs list.
    assert.equal(state.terminalEntries[1].kind, "warning");
    const saveRequest = requests.find((request) => request.path === "/api/state/save");
    assert.ok(saveRequest);
    assert.equal(JSON.parse(saveRequest.options.body).state.setupRun.status, "warning");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("setup stream EOF before complete marks setup failed", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const requests = [];
  const stream = setupStreamResponse();
  globalThis.fetch = (path, options) => {
    if (path === "/api/network-settings") return setupNetworkSettings();
    requests.push({ path, options });
    if (path === "/api/state/save") {
      return Promise.resolve(new Response("{}", { status: 200, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(stream.response);
  };

  try {
    const setupPromise = runSetup();
    await waitUntil(() => requests.length === 1);

    stream.write({ type: "step-start", step: { id: "install", label: "Install tool", command: "/bin/sh install.sh" } });
    stream.close();
    await setupPromise;

    assert.equal(state.setupRun.status, "failed");
    assert.match(state.setupRun.error, /Setup stream ended before completion/);
    assert.equal(state.terminalEntries[1].kind, "error");
    const saveRequest = requests.find((request) => request.path === "/api/state/save");
    assert.ok(saveRequest);
    assert.equal(JSON.parse(saveRequest.options.body).state.setupRun.status, "failed");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("data source errors do not block retries", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  let attempts = 0;
  globalThis.fetch = (path) => {
    attempts += 1;
    if (attempts === 1) {
      return Promise.resolve(new Response(JSON.stringify({ error: "temporary failure" }), { status: 500, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(new Response(JSON.stringify({ options: [{ id: "hg38", label: "GRCh38" }] }), { status: 200, headers: { "content-type": "application/json" } }));
  };

  try {
    ensureDataSource("control:reference", { command: { executable: "echo" } }, {});
    await waitUntil(() => state.dataSourceErrors.has("control:reference"));

    retryDataSource("control:reference");
    ensureDataSource("control:reference", { command: { executable: "echo" } }, {});
    await waitUntil(() => state.dataSourcePayloads.has("control:reference"));

    assert.equal(attempts, 2);
    assert.equal(state.dataSourceErrors.has("control:reference"), false);
    assert.equal(state.fieldValues.reference, "hg38");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

for (const previousResult of ["cached", "in flight"]) {
  test(`Change Setting Only refreshes a relative Reference Data path with an old result ${previousResult}`, async (t) => {
    resetState();
    const oldSetting = "~/old-reference";
    const newSetting = "~/new-reference";
    const setting = { id: "ref_path", key: "reference_library", kind: "path", moveContents: true };
    const pathControl = { id: "ref_path", kind: "path", pathDisplay: "absolute", pathDisplaySource: "reference_data" };
    const renderPath = () => renderTextControl(pathControl);
    const query = () => ensureDataSource("control:reference_data", { controlID: "reference_data" }, { fieldValues: { ...state.fieldValues } });
    const resolved = (value) => Response.json({ displayPaths: { ref_path: value.replace("~", "/home/user") } });
    state.fieldValues.ref_path = state.configValues["settings.ref_path"] = oldSetting;
    let completeOld;
    const pendingOld = new Promise((resolve) => { completeOld = resolve; });
    let saved;
    t.mock.method(globalThis, "fetch", (url, init) => {
      const payload = JSON.parse(init.body);
      if (url === "/api/datasource") {
        const value = payload.context.fieldValues.ref_path;
        return value === oldSetting && previousResult === "in flight" ? pendingOld : resolved(value);
      }
      if (url === "/api/config/save") {
        saved = payload.values.reference_library;
        return Response.json({ path: "/config.toml" });
      }
      assert.equal(url, "/api/state/save");
      return Response.json({});
    });
    query();
    if (previousResult === "cached") {
      await waitUntil(() => renderPath().includes('value="/home/user/old-reference"'));
    }
    await configSettingChanged(newSetting, setting, { id: "settings" });
    let confirmSettingOnly;
    bindWorkspaceLocationDialog({
      querySelector: (selector) => selector === "[data-workspace-location-setting-only]"
        ? { addEventListener: (_type, callback) => { confirmSettingOnly = callback; } }
        : null,
      querySelectorAll: () => [],
    });
    await confirmSettingOnly();
    query();
    await waitUntil(() => renderPath().includes('value="/home/user/new-reference"'));
    completeOld(resolved(oldSetting));
    await new Promise(setImmediate);
    assert.match(renderPath(), /value="\/home\/user\/new-reference"/);
    assert.equal(saved, newSetting);
  });
}

test("setup holds data sources while running and reloads failed ones when it ends", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const dataSourceRequests = [];
  const stream = setupStreamResponse();
  globalThis.fetch = (path) => {
    if (path === "/api/network-settings") return setupNetworkSettings();
    if (path === "/api/setup/stream") {
      return Promise.resolve(stream.response);
    }
    if (path === "/api/state/save") {
      return Promise.resolve(new Response("{}", { status: 200, headers: { "content-type": "application/json" } }));
    }
    dataSourceRequests.push(path);
    if (dataSourceRequests.length === 1) {
      return Promise.resolve(new Response(JSON.stringify({ error: "runtime is not installed" }), { status: 500, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(new Response(JSON.stringify({ options: [{ id: "hg38", label: "GRCh38" }] }), { status: 200, headers: { "content-type": "application/json" } }));
  };

  try {
    ensureDataSource("control:reference", { command: { executable: "echo" } }, {});
    await waitUntil(() => state.dataSourceErrors.has("control:reference"));

    const setupPromise = runSetup();
    await waitUntil(() => state.setupRun?.status === "running");
    retryDataSource("control:reference");
    ensureDataSource("control:reference", { command: { executable: "echo" } }, {});
    assert.equal(dataSourceRequests.length, 1);

    state.dataSourceErrors.set("control:reference", { code: "setup-required", details: "failed before setup" });
    stream.write({ type: "complete", result: { status: "ok", results: [] } });
    stream.close();
    await setupPromise;
    assert.equal(state.dataSourceErrors.has("control:reference"), false);

    ensureDataSource("control:reference", { command: { executable: "echo" } }, {});
    await waitUntil(() => state.dataSourcePayloads.has("control:reference"));
    assert.equal(dataSourceRequests.length, 2);
    assert.equal(state.fieldValues.reference, "hg38");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("opens the bundle workspace through the server API", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = (path, options) => {
    requests.push({ path, options });
    return Promise.resolve(new Response("{\"ok\":true}", { status: 200, headers: { "content-type": "application/json" } }));
  };

  try {
    await openBundleWorkspace();

    assert.equal(requests.length, 1);
    assert.equal(requests[0].path, "/api/open-bundle-workspace");
    assert.equal(requests[0].options.method, "POST");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

const actionReference = { pageID: "main", sectionID: "run", actionID: "run" };

test("action terminal streams progress and logs only command GUI inputs", async () => {
  resetState();
  state.manifest.pages = [
    {
      sections: [
        {
          controls: [
            { id: "genome_library", label: "Genome library", kind: "path" },
            { id: "api_token", label: "API token", kind: "text" },
            {
              id: "settings",
              label: "Settings",
              kind: "configEditor",
              settings: [{ id: "output_directory", key: "output_directory", label: "Output directory" }],
            },
          ],
        },
      ],
    },
  ];
  const originalFetch = globalThis.fetch;
  const requests = [];
  const stream = setupStreamResponse();
  globalThis.fetch = (path, options) => {
    requests.push({ path, options });
    return Promise.resolve(stream.response);
  };

  try {
    const actionPromise = runAction(
      { title: "Download Test Genome", command: { executable: "/bin/echo", arguments: ["{{genome_library}}", "{{api_token}}"] } },
      {
        fieldValues: { genome_library: "/tmp/genomes", api_token: "super-secret" },
        checkedOptions: {},
        configValues: { "settings.output_directory": "/tmp/out", genome_library: "/tmp/genomes" },
        rowValues: {},
        bundleRootPath: "/bundle",
        placeholderLabels: {
          genome_library: "Genome library",
          api_token: "API token",
          "settings.output_directory": "Output directory",
        },
      }, actionReference);
    await waitUntil(() => requests.length === 1);

    assert.equal(requests[0].path, "/api/run/stream");
    assert.equal(requests[0].options.method, "POST");
    assert.match(state.terminalEntries[1].body, /with inputs Genome library=\/tmp\/genomes, API token=<redacted>/);
    assert.doesNotMatch(state.terminalEntries[1].body, /super-secret/);
    assert.doesNotMatch(state.terminalEntries[1].body, /Output directory/);
    assert.match(state.terminalEntries[1].body, /\[queued\] Preparing command environment/);

    stream.write({ type: "start", command: "/bin/echo /tmp/genomes" });
    await waitUntil(() => /\[running\] Started/.test(state.terminalEntries[1].body));

    stream.write({ type: "output", stream: "stdout", text: "downloading\n" });
    await waitUntil(() => /downloading/.test(state.terminalEntries[1].body));

    stream.write({
      type: "complete",
      result: {
        exitCode: 0,
        stdout: "downloading\n",
        stderr: "",
        command: "/bin/echo /tmp/genomes",
      },
    });
    stream.close();
    await actionPromise;

    assert.match(
      state.terminalEntries[1].body,
      /Executing action "Download Test Genome" with inputs Genome library=\/tmp\/genomes, API token=<redacted>/);
    assert.doesNotMatch(state.terminalEntries[1].body, /with args/);
    assert.doesNotMatch(state.terminalEntries[1].body, /super-secret/);
    assert.match(state.terminalEntries[1].body, /exit 0/);
    assert.equal(state.terminalEntries[1].kind, "success");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("a quiet action runs without a Jobs entry or terminal tab, and its failure opens only an error tab", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const requests = [];
  let exitCode = 0;
  globalThis.fetch = (path, options) => {
    requests.push({ path, options });
    const stream = setupStreamResponse();
    stream.write({ type: "start", command: "tool remove a.bam" });
    stream.write({ type: "output", stream: "stderr", text: "no such file\n" });
    stream.write({ type: "complete", result: { exitCode, stdout: "", stderr: "", command: "tool remove a.bam" } });
    stream.close();
    return Promise.resolve(stream.response);
  };
  const quietAction = { title: "Remove Files", quiet: true, command: { executable: "tool", arguments: ["remove", "a.bam"] } };
  const context = { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle" };

  try {
    const entriesBefore = state.terminalEntries.length;
    await runAction(quietAction, context, actionReference);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].path, "/api/run/stream");
    assert.equal(state.jobHistory.length, 0, "no Jobs entry");
    assert.equal(state.terminalEntries.length, entriesBefore, "no terminal tab");

    exitCode = 2;
    await runAction(quietAction, context, actionReference);
    assert.equal(state.jobHistory.length, 0, "a failure adds no Jobs entry either");
    const failure = state.terminalEntries.at(-1);
    assert.equal(failure.kind, "error");
    assert.equal(failure.title, "Remove Files");
    assert.match(failure.body, /no such file/);
    assert.match(failure.body, /exit 2/);
    assert.equal(failure.status?.severity, "error");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("the Jobs tab lists each run with its outcome, start time and main input file, even after its tab is closed", async () => {
  resetState();
  const { renderJobsList } = await import("../dist/web/src/client/jobs-list.js");
  const { closeTerminalTab } = await import("../dist/web/src/client/terminal.js");
  const originalFetch = globalThis.fetch;
  const streams = [setupStreamResponse(), setupStreamResponse()];
  let requests = 0;
  globalThis.fetch = () => Promise.resolve(streams[requests++].response);
  state.manifest.pages = [{ id: "bam", sections: [{ id: "inputs", controls: [
    { id: "out", kind: "path", pathType: "directory" },
    { id: "bam", kind: "path", pathType: "file" },
  ] }] }];
  const context = {
    fieldValues: { bam: "/data/genomes/HG002.bam", out: "/tmp/out" },
    checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle", placeholderLabels: {},
  };
  const action = { title: "Sort BAM", command: { executable: "tool", arguments: ["--out", "{{out}}", "{{bam}}"] } };

  try {
    const sortRun = runAction(action, context, actionReference, { prerequisitesChecked: true });
    streams[0].write({ type: "complete", result: { exitCode: 2, command: "tool", stderr: "" } });
    streams[0].close();
    await sortRun;

    const indexRun = runAction({ ...action, title: "Index BAM" }, context, actionReference, { prerequisitesChecked: true });
    await waitUntil(() => requests === 2);
    closeTerminalTab(state.terminalEntries.findIndex((entry) => entry.title === "Index BAM"));
    streams[1].write({ type: "complete", result: { exitCode: 0, command: "tool", stderr: "" } });
    streams[1].close();
    await indexRun;

    const html = renderJobsList(state.terminalEntries[0]);
    const rows = [...html.matchAll(/<tr class="jobs-row ([a-z]+)">([\s\S]*?)<\/tr>/g)];
    assert.deepEqual(rows.map(([, kind]) => kind), ["success", "error"]);
    assert.match(rows[1][2], /Sort BAM[\s\S]*Failed[\s\S]*<time datetime="[^"]+">[\s\S]*title="\/data\/genomes\/HG002\.bam">HG002\.bam</);
    assert.match(rows[0][2], /Index BAM[\s\S]*Succeeded/);
    assert.equal(state.terminalEntries.some((entry) => entry.title === "Index BAM"), false);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("review regression: a job's File is its declared primaryInput, else its first file path control, relative or not", async () => {
  resetState();
  const { renderJobsList } = await import("../dist/web/src/client/jobs-list.js");
  state.manifest.pages = [{ id: "p", sections: [{ id: "s", controls: [
    { id: "folder", kind: "path", pathType: "directory" },
    { id: "report", kind: "path", pathType: "file" },
    { id: "sample", kind: "path", pathType: "file" },
  ] }] }];
  const originalFetch = globalThis.fetch;
  const streams = [setupStreamResponse(), setupStreamResponse()];
  let requests = 0;
  globalThis.fetch = () => Promise.resolve(streams[requests++].response);
  const context = {
    fieldValues: { folder: "/data/batch", report: "/tmp/batch.yaml", sample: "HG002.bam" },
    checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle", placeholderLabels: {},
  };

  try {
    const runs = [
      runAction({ title: "Batch", primaryInput: "folder", command: { executable: "tool", arguments: ["{{report}}", "{{folder}}"] } }, context, actionReference, { prerequisitesChecked: true }),
      runAction({ title: "Info", command: { executable: "tool", arguments: ["{{folder}}", "{{sample}}"] } }, context, actionReference, { prerequisitesChecked: true }),
    ];
    for (const stream of streams) {
      stream.write({ type: "complete", result: { exitCode: 0, command: "tool", stderr: "" } });
      stream.close();
    }
    await Promise.all(runs);

    const html = renderJobsList(state.terminalEntries[0]);
    assert.match(html, /Info[\s\S]*title="HG002\.bam">HG002\.bam<[\s\S]*Batch[\s\S]*title="\/data\/batch">batch</);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("review regression: the 40-tab cap drops finished tabs before a running job's, never the Jobs tab, and the job finishes in the list", async () => {
  resetState();
  const { renderJobsList } = await import("../dist/web/src/client/jobs-list.js");
  const { appendTerminal } = await import("../dist/web/src/client/terminal.js");
  const originalFetch = globalThis.fetch;
  const stream = setupStreamResponse();
  globalThis.fetch = () => Promise.resolve(stream.response);
  const context = { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle", placeholderLabels: {} };

  try {
    const run = runAction({ title: "Align", command: { executable: "tool" } }, context, actionReference, { prerequisitesChecked: true });
    appendTerminal("config", "Settings", "settings loaded");
    for (let index = 0; index < 45; index += 1) {
      appendTerminal("error", `Notice ${index}`);
    }
    assert.equal(state.terminalEntries.length, 40);
    assert.equal(state.terminalEntries[1].title, "Align");
    assert.equal(state.terminalEntries.at(-1).title, "Notice 44");
    stream.write({ type: "complete", result: { exitCode: 0, command: "tool", stderr: "" } });
    stream.close();
    await run;

    assert.equal(state.terminalEntries.length, 40);
    assert.equal(state.terminalEntries[0].kind, "main");
    const html = renderJobsList(state.terminalEntries[0]);
    assert.match(html, /<tr class="jobs-row success">[\s\S]*Align/);
    assert.match(html, /settings loaded/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("#1970: closing a job log leaves the submission and its reopenable output running", async (t) => {
  resetState();
  state.isTerminalVisible = true;
  const { closeTerminalTab, openJob, renderTerminalPane } = await import("../dist/web/src/client/terminal.js");
  const stream = setupStreamResponse();
  let signal;
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    signal = init.signal;
    return stream.response;
  });
  const run = runAction({
    title: "Coverage", command: { executable: "tool" }, serverOperation: { operation: "coverage" },
  }, { fieldValues: {} }, actionReference, { prerequisitesChecked: true });
  stream.write({ type: "submission-pending", jobID: "original-job-id" });
  await waitUntil(() => state.jobHistory[0]?.pendingJobID === "original-job-id");
  assert.match(renderTerminalPane(), /aria-label="Close log for Coverage"/);

  closeTerminalTab(1);

  assert.equal(signal.aborted, false);
  assert.equal(state.terminalEntries.length, 1);
  assert.match(renderTerminalPane(), /data-job-open[^>]*>[\s\S]*Coverage[\s\S]*Running/);

  stream.write({ type: "start", command: "coverage" });
  stream.write({ type: "output", text: "progress after closing\n" });
  await waitUntil(() => state.jobHistory[0]?.body.includes("progress after closing"));
  openJob(state.jobHistory[0].id);
  assert.match(renderTerminalPane(), /progress after closing/);
  stream.write({ type: "complete", result: { exitCode: 0, command: "coverage" } });
  stream.close();
  await run;
  assert.doesNotMatch(renderTerminalPane(), /data-job-stop/);
  assert.match(renderTerminalPane(), /exit 0/);
});

for (const [scenario, outcome] of [
  ["confirm Stop", "Cancelled"],
  ["dismiss Stop", "Succeeded"],
  ["finish before Stop reaches the server", "Succeeded"],
  ["reject Stop", "Succeeded"],
]) {
  test(`#1970: ${scenario} leaves the job ${outcome.toLowerCase()}`, async (t) => {
    resetState();
    const { requestStopJob } = await import("../dist/web/src/client/job-controls.js");
    const { cancelConfirmation, confirmPending, renderConfirmationDialog } = await import("../dist/web/src/client/view/confirmation.js");
    const { closeTerminalTab, renderTerminalPane } = await import("../dist/web/src/client/terminal.js");
    state.isTerminalVisible = true;
    const stream = setupStreamResponse();
    const complete = () => stream.write({ type: "complete", result: { exitCode: 0, command: "tool" } });
    let signal;
    let stopRequests = 0;
    t.mock.method(globalThis, "fetch", async (url, init) => {
      if (url === "/api/run/stop") {
        stopRequests += 1;
        if (scenario === "reject Stop") return Response.json({ error: "Stop failed" }, { status: 500 });
        if (outcome === "Cancelled") stream.write({ type: "cancelled" });
        else complete();
        stream.close();
        return Response.json({ ok: true });
      }
      signal = init.signal;
      return stream.response;
    });
    const page = JSON.parse(await readFile(new URL("../../examples/WGSExtract/pages/reference-genomes.json", import.meta.url), "utf8"));
    const referenceIndex = page.sections.flatMap((section) => section.controls.flatMap((control) => control.rowActions ?? []))
      .find((action) => action.id === "ref-index");
    const run = runAction({ ...referenceIndex, title: "Index" }, { rowValues: { ref: "/data/A&B.fa" } }, actionReference, { prerequisitesChecked: true });
    const [job] = state.jobHistory;
    stream.write({ type: "stop-available" });
    await waitUntil(() => renderTerminalPane().includes("data-job-stop"));
    closeTerminalTab(1);
    assert.match(renderTerminalPane(), /data-job-stop[^>]*>Stop job…</);

    requestStopJob(job.id);
    assert.equal(stopRequests, 0);
    const dialog = renderConfirmationDialog();
    assert.match(dialog, /Index[^<]*\/data\/A&amp;B\.fa/);
    assert.match(dialog, /data-confirm-run[^>]*>Stop job</);
    if (scenario === "dismiss Stop") {
      cancelConfirmation();
      assert.equal(stopRequests, 0);
      complete();
      stream.close();
    } else {
      await confirmPending();
      assert.equal(stopRequests, 1);
      if (scenario === "reject Stop") {
        assert.match(renderTerminalPane(), /jobs-status">Running</);
        assert.match(renderTerminalPane(), /data-job-stop/);
        complete();
        stream.close();
      }
    }
    await run;
    assert.equal(signal.aborted, false);
    assert.match(renderTerminalPane(), new RegExp(`jobs-status">${outcome}<`));
  });
}

test("#1970: many running logs leave a connection for Stop, and queued jobs can be cancelled", async (t) => {
  resetState();
  const { requestStopJob } = await import("../dist/web/src/client/job-controls.js");
  const { renderJobsList } = await import("../dist/web/src/client/jobs-list.js");
  const { renderTerminalPane } = await import("../dist/web/src/client/terminal.js");
  const { confirmPending } = await import("../dist/web/src/client/view/confirmation.js");
  const streams = new Map();
  const complete = (stream) => {
    stream.write({ type: "complete", result: { exitCode: 0, command: "tool" } });
    stream.close();
  };
  let draining = false;
  let delayedReady;
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/api/network-settings") return setupNetworkSettings();
    if (url === "/api/state/save") return Response.json({});
    if (url === "/api/setup/stream") return new Response('{"type":"complete","result":{"status":"success","results":[]}}\n');
    if (url === "/api/workspace-location/move") {
      return new Response('{"type":"error","error":"Workspace busy"}\n');
    }
    const { runID } = JSON.parse(init.body);
    if (url === "/api/run/stop") {
      const { stream } = streams.get(runID);
      stream.write({ type: "cancelled" });
      stream.close();
      streams.delete(runID);
      return Response.json({ ok: true });
    }
    const stream = setupStreamResponse();
    streams.set(runID, { stream, signal: init.signal });
    if (draining) complete(stream);
    else if (runID !== delayedReady) stream.write({ type: "stop-available" });
    return stream.response;
  });
  const action = { title: "Long job", command: { executable: "tool" } };
  const runs = Array.from({ length: 6 }, (_value, index) => runAction(
    { ...action, title: `Long job ${index}` }, {}, actionReference, { prerequisitesChecked: true },
  ));
  const [first, ...others] = state.jobHistory;
  const queued = others.at(-1);
  const promoted = others.at(-2);
  delayedReady = promoted.id;
  let setup;
  try {
    assert.match(renderJobsList(undefined), /jobs-status">Queued</);
    assert.ok(streams.size < runs.length, "do not fill Chromium's six HTTP/1.1 connections");
    state.workspaceMove = { folder: "/new", running: false, percent: 0 };
    let confirmMove;
    bindWorkspaceLocationDialog({
      querySelector: () => null,
      querySelectorAll: (selector) => selector === "[data-workspace-location-confirm]"
        ? [{ addEventListener: (_type, callback) => { confirmMove = callback; } }]
        : [],
    });
    const move = confirmMove();
    await waitUntil(() => !state.workspaceMove);
    await move;
    assert.match(state.terminalEntries.at(-1).body, /Workspace busy/);

    state.isTerminalVisible = false;
    state.labels.terminalRunningCountFormat = "%{title} · %{count} running";
    const runningCount = streams.size;
    setup = runSetup(true);
    await waitUntil(() => state.setupRun?.status === "running");
    assert.match(renderTerminalPane(), new RegExp(`· ${runningCount} running`));

    requestStopJob(queued.id);
    await confirmPending();
    assert.equal(streams.has(queued.id), false);
    requestStopJob(promoted.id);
    complete(streams.get(first.id).stream);
    streams.delete(first.id);
    await waitUntil(() => streams.has(promoted.id));
    const promotedStream = streams.get(promoted.id);
    await confirmPending();
    assert.equal(promotedStream.signal.aborted, false, "do not abort the stream after the job was submitted");
    promotedStream.stream.write({ type: "stop-available" });
    await waitUntil(() => !streams.has(promoted.id));
    assert.match(renderJobsList(undefined), /jobs-status">Cancelled</);
  } finally {
    draining = true;
    for (const { stream } of streams.values()) complete(stream);
    await Promise.all(runs);
    await setup;
  }
  assert.equal(streams.has(queued.id), false);
  assert.match(renderJobsList(undefined), /jobs-status">Succeeded</);
});

for (const stage of ["unconfirmed submission", "truncated submission", "truncated running job", "truncated command fallback"]) {
  test(`#1970: Jobs reports the correct outcome for a ${stage}`, async (t) => {
    resetState();
    const { closeTerminalTab, openJob, renderTerminalPane } = await import("../dist/web/src/client/terminal.js");
    state.isTerminalVisible = true;
    state.labels.terminalJobSubmissionUnknown = "The server may still be running this job.";
    const stream = setupStreamResponse();
    t.mock.method(globalThis, "fetch", async () => stream.response);
    const run = runAction({
      title: "Coverage", command: { executable: "tool" }, serverOperation: { operation: "coverage" },
    }, { fieldValues: {} }, actionReference, { prerequisitesChecked: true });
    closeTerminalTab(1);
    const accepted = stage === "truncated running job";
    const fallback = stage === "truncated command fallback";
    if (accepted || fallback) stream.write({ type: "start", command: "coverage", ...(accepted ? { jobID: "original-job-id" } : {}) });
    else stream.write({ type: "submission-pending", jobID: "original-job-id" });
    if (stage === "unconfirmed submission") stream.write({ type: "status-unknown", jobID: "original-job-id" });
    stream.close();
    await run;
    assert.match(renderTerminalPane(), fallback ? /jobs-status">Failed</ : /jobs-status">Status unknown</);
    assert.doesNotMatch(renderTerminalPane(), /data-job-stop/);
    openJob(state.jobHistory[0].id);
    if (!fallback) assert.match(renderTerminalPane(), /may still be running[\s\S]*original-job-id/);
  });
}

test("#1971: a completed action with structured warnings shows the count and links to the card", async (t) => {
  const { renderJobsList } = await import("../dist/web/src/client/jobs-list.js");
  resetState();
  const stream = setupStreamResponse();
  t.mock.method(globalThis, "fetch", async () => stream.response);
  const run = runAction({ title: "Basic Info", command: { executable: "tool" } }, { fieldValues: {} }, actionReference);
  stream.write({ type: "complete", result: { exitCode: 0, command: "tool", historyCardID: "saved-card-1", resultDocument: {
    status: "ok",
    warnings: [{ code: "reads_unavailable", message: "No reads could be read" }],
    outputs: [{ path: "sample.card.html", role: "result_card", exists: true }],
  } } });
  stream.close();
  await run;

  const html = renderJobsList(state.terminalEntries[0]);
  assert.match(html, /data-job-result-card="saved-card-1"[^>]*>Completed · 1 warning<\/button>/);
  assert.doesNotMatch(html, /Succeeded/);
});

test("an action's result document reaches its terminal tab, and a usage error its notice until the next run", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const streams = [setupStreamResponse(), setupStreamResponse()];
  let requests = 0;
  globalThis.fetch = () => Promise.resolve(streams[requests++].response);
  const context = { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle", placeholderLabels: {} };
  const action = { title: "Call SVs", command: { executable: "/bin/echo", arguments: [] } };
  const document = { format: "wgsextract.result/1", status: "failed", error: { kind: "usage", message: "--pacbio and --ont cannot be combined." }, outputs: [], warnings: [], metrics: {} };

  try {
    const failing = runAction(action, context, actionReference);
    await waitUntil(() => requests === 1);
    streams[0].write({ type: "complete", result: { exitCode: 2, command: "/bin/echo", stderr: "", resultDocument: document } });
    streams[0].close();
    await failing;

    assert.equal(state.terminalEntries.at(-1).result.status, "failed");
    assert.deepEqual([...state.actionResultNotices.values()], [{ kind: "usage", message: "--pacbio and --ont cannot be combined." }]);

    const rerun = runAction(action, context, actionReference);
    await waitUntil(() => requests === 2);
    assert.equal(state.actionResultNotices.size, 0);
    streams[1].close();
    await rerun;
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("review regression: an older run finishing last does not restore its notice, and a row's notice stays on its row", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const streams = [setupStreamResponse(), setupStreamResponse(), setupStreamResponse()];
  let requests = 0;
  globalThis.fetch = () => Promise.resolve(streams[requests++].response);
  const rowContext = (genome) => ({ fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: { genome }, bundleRootPath: "/bundle", placeholderLabels: {} });
  const action = { id: "run", title: "Index", command: { executable: "/bin/echo", arguments: [] } };
  const usage = { exitCode: 2, command: "/bin/echo", stderr: "", resultDocument: { format: "wgsextract.result/1", status: "failed", error: { kind: "usage", message: "Choose a FASTA." }, outputs: [], warnings: [], metrics: {} } };
  const finish = (index, result) => {
    streams[index].write({ type: "complete", result });
    streams[index].close();
  };

  try {
    const older = runAction(action, rowContext("hg38"), actionReference);
    await waitUntil(() => requests === 1);
    const newer = runAction(action, rowContext("hg38"), actionReference);
    await waitUntil(() => requests === 2);
    finish(1, { exitCode: 0, command: "/bin/echo", stderr: "" });
    await newer;
    finish(0, usage);
    await older;
    assert.equal(state.actionResultNotices.size, 0);

    const failing = runAction(action, rowContext("hg19"), actionReference);
    await waitUntil(() => requests === 3);
    finish(2, usage);
    await failing;
    const owner = { pageID: "main", sectionID: "run" };
    assert.match(renderActions([action], rowContext("hg19"), owner, true), /result-notice/);
    assert.doesNotMatch(renderActions([action], rowContext("hg38"), owner, true), /result-notice/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("action terminal marks truncated streams as errors", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const stream = setupStreamResponse();
  globalThis.fetch = () => Promise.resolve(stream.response);

  try {
    const actionPromise = runAction(
      { title: "Long Action", command: { executable: "/bin/echo", arguments: [] } },
      {
        fieldValues: {},
        checkedOptions: {},
        configValues: {},
        rowValues: {},
        bundleRootPath: "/bundle",
        placeholderLabels: {},
      }, actionReference);

    stream.write({ type: "start", command: "/bin/echo" });
    await waitUntil(() => /\[running\] Started/.test(state.terminalEntries[1].body));
    stream.close();
    await actionPromise;

    assert.equal(state.terminalEntries[1].kind, "error");
    assert.match(state.terminalEntries[1].body, /Action stream ended before completion/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("#1975 aborting a streamed install no longer leaves it running in the Jobs bar", async (t) => {
  resetState();
  const { streamCommand } = await import("../dist/web/src/client/operations-actions.js");
  const { renderTerminalPane } = await import("../dist/web/src/client/terminal.js");
  const controller = new AbortController();
  state.labels.terminalRunningCountFormat = "%{title} · %{count} running";
  t.mock.method(globalThis, "fetch", (_url, { signal }) => new Promise((_resolve, reject) => {
    signal.addEventListener("abort", () => reject(signal.reason), { once: true });
  }));
  const install = streamCommand({ title: "Install gene viewer data" }, {}, "/api/run/stream", {}, null, { signal: controller.signal });
  state.isTerminalVisible = false;
  assert.match(renderTerminalPane(), /1 running/);
  controller.abort();
  await install;
  assert.doesNotMatch(renderTerminalPane(), /1 running/);
});

test("action terminal marks streamed error events as errors", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const stream = setupStreamResponse();
  globalThis.fetch = () => Promise.resolve(stream.response);

  try {
    const actionPromise = runAction(
      { title: "Long Action", command: { executable: "/bin/echo", arguments: [] } },
      {
        fieldValues: {},
        checkedOptions: {},
        configValues: {},
        rowValues: {},
        bundleRootPath: "/bundle",
        placeholderLabels: {},
      }, actionReference);

    stream.write({ type: "start", command: "/bin/echo" });
    stream.write({ type: "output", stream: "stdout", text: "before failure\n" });
    stream.write({ type: "error", error: "Simulated stream failure" });
    stream.close();
    await actionPromise;

    assert.equal(state.terminalEntries[1].kind, "error");
    assert.match(state.terminalEntries[1].body, /before failure/);
    assert.match(state.terminalEntries[1].body, /Simulated stream failure/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("action terminal reports invalid stream JSON events clearly", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const stream = setupStreamResponse();
  globalThis.fetch = () => Promise.resolve(stream.response);

  try {
    const actionPromise = runAction(
      { title: "Long Action", command: { executable: "/bin/echo", arguments: [] } },
      {
        fieldValues: {},
        checkedOptions: {},
        configValues: {},
        rowValues: {},
        bundleRootPath: "/bundle",
        placeholderLabels: {},
      }, actionReference);

    stream.write({ type: "start", command: "/bin/echo" });
    stream.writeRaw("{not-json}\n");
    stream.close();
    await actionPromise;

    assert.equal(state.terminalEntries[1].kind, "error");
    assert.match(state.terminalEntries[1].body, /Action stream returned invalid JSON event: \{not-json\}/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("#530 and #1973: section visibility uses its own page's data", async () => {
  resetState();
  const originalFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = (path, request) => {
    requests.push(path);
    const { source } = JSON.parse(request.body);
    return Promise.resolve(Response.json({ values: { methylationReady: String(source.pageID === "vcf") } }));
  };
  const page = {
    id: "vcf",
    title: "VCF",
    sections: [{
      id: "methylation",
      title: "Methylation pileup",
      dataSource: { path: "scripts/state.sh" },
      visibleWhen: [{ placeholder: "methylationReady", equals: "true" }],
    }],
  };

  try {
    assert.doesNotMatch(renderPage(page), /Methylation pileup/);
    await waitUntil(() => state.dataSourcePayloads.has("section:methylation"));
    assert.deepEqual(requests, ["/api/datasource"]);
    assert.match(renderPage(page), /Methylation pileup/);
    const otherPage = { ...page, id: "other-vcf" };
    assert.doesNotMatch(renderPage(otherPage), /Methylation pileup/);
    await waitUntil(() => state.loadingDataSources.size === 0);
    assert.doesNotMatch(renderPage(otherPage), /Methylation pileup/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("#1973: a page collects setup failures in one card and leaves independent errors by their lists", async (t) => {
  resetState();
  Object.assign(state.labels, {
    dataSourceDetailsTitle: "Details",
    dataSourceCommandUnavailableTitle: "A command needed to load this data is unavailable.",
    dataSourceSetupRequiredTitle: "Finish setting up WGS Extract to use this page",
    setupRunButtonTitle: "Run Setup",
    libraryEmptyTitle: "No library items are defined.",
    retryButtonTitle: "Retry",
  });
  const dataSource = { path: "scripts/run-wgsextract.sh" };
  const list = (id, label) => ({ id, kind: "libraryList", label, dataSource });
  const page = {
    id: "references",
    title: "References",
    sections: [
      { id: "first", title: "Reference settings", dataSource },
      { id: "library", controls: [list("blocked", "Local library"), list("independent", "Independent library")] },
      { id: "empty", controls: [list("empty", "New library")] },
    ],
  };
  t.mock.method(globalThis, "fetch", async (_path, request) => {
    const { source } = JSON.parse(request.body);
    if (source.pageID === "other" || source.controlID === "empty") return Response.json({ rows: [] });
    const diagnostic = source.controlID === "independent"
      ? { code: "command-unavailable", details: "missing <independent-tool>" }
      : { code: "setup-required", details: "runtime is not installed at /app/runtime" };
    return Response.json({ error: "raw script error", dataSourceError: diagnostic }, { status: 500 });
  });

  state.setupRun = { status: "running", results: [] };
  assert.doesNotMatch(renderPage(page), /No library items are defined/);
  state.setupRun = { status: "failed", results: [] };
  renderPage(page);
  await waitUntil(() => state.loadingDataSources.size === 0);
  const html = renderPage(page);
  const withoutDetails = html.replace(/<details\b[\s\S]*?<\/details>/g, "");
  assert.equal((html.match(/data-page-setup-required/g) ?? []).length, 1);
  assert.match(withoutDetails, /Finish setting up WGS Extract to use this page[\s\S]*data-open-setup-review>Run Setup/);
  assert.doesNotMatch(withoutDetails, /runtime is not installed|raw script error|independent-tool/);
  assert.match(html, /<summary>Details<\/summary><pre>runtime is not installed at \/app\/runtime<\/pre>/);
  assert.match(html, /Independent library[\s\S]*A command needed to load this data is unavailable\.[\s\S]*data-retry-source="control:independent"[\s\S]*<summary>Details<\/summary><pre>missing &lt;independent-tool&gt;<\/pre>/);
  assert.equal((html.match(/data-retry-source=/g) ?? []).length, 1);
  assert.equal((html.match(/No library items are defined\./g) ?? []).length, 1);
  assert.match(html, /New library[\s\S]*No library items are defined\./);
  const otherPage = { id: "other", title: "Other", sections: [{ id: "library", controls: [list("blocked", "Other library")] }] };
  assert.doesNotMatch(renderPage(otherPage), /data-page-setup-required|No library items are defined/);
  await waitUntil(() => state.loadingDataSources.size === 0);
  assert.match(renderPage(otherPage), /Other library[\s\S]*No library items are defined\./);
  renderPage(page);
  await waitUntil(() => state.loadingDataSources.size === 0);
  assert.match(renderPage(page), /data-page-setup-required/);
});

test("#1230 changing a setting saves only that setting, never this window's older values of the rest", async () => {
  resetState();
  const { configSettingChanged, fieldValueChanged } = await import("../dist/web/src/client/operations.js");
  const control = {
    id: "paths",
    kind: "configEditor",
    configFile: { path: "{{usersWorkspace}}/config.toml", format: "toml" },
    settings: [
      { id: "out_dir", key: "output_directory", kind: "path" },
      { id: "ref_path", key: "reference_library", kind: "path" },
    ],
  };
  state.manifest = { pages: [{ id: "settings", title: "Settings", sections: [{ id: "s", controls: [control] }] }] };
  state.uiMode = "advanced";
  state.configValues = { "paths.out_dir": "/loaded/output", "paths.ref_path": "/loaded/lib" };
  const saved = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = (path, options) => {
    if (path === "/api/config/save") {
      saved.push(JSON.parse(options.body).values);
      return Promise.resolve(new Response(JSON.stringify({ path: "/u/config.toml", keyCount: 1 }), { status: 200, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(new Response("{}", { status: 200, headers: { "content-type": "application/json" } }));
  };
  try {
    await configSettingChanged("/new/output", control.settings[0], control);
    await fieldValueChanged("/bound/lib", { id: "ref_path", kind: "path" });
    assert.deepEqual(saved, [{ output_directory: "/new/output" }, { reference_library: "/bound/lib" }]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("1087 Basic mode ignores advanced-only overrides without erasing shared settings", async () => {
  resetState();
  const { saveConfig, configSettingChanged, fieldValueChanged } = await import("../dist/web/src/client/operations.js");
  const { commandContext, configDataSourceContext } = await import("../dist/web/src/client/model.js");
  const control = {
    id: "paths",
    kind: "configEditor",
    configFile: { path: "{{usersWorkspace}}/config.toml", format: "toml" },
    settings: [
      { id: "out_dir", key: "output_directory", kind: "path", advancedOnly: true },
      { id: "threads", key: "cpu_threads", kind: "text", value: 4, advancedOnly: true },
      { id: "ref_path", key: "reference_library", kind: "path", moveContents: true },
    ],
  };
  state.manifest = { pages: [{ id: "settings", title: "Settings", sections: [{ id: "s", controls: [control, { id: "threads", kind: "text", value: 4, advancedOnly: true }] }] }] };
  state.configValues = { "paths.out_dir": "/chosen/output", "paths.ref_path": "/lib", "paths.threads": 8 };
  state.fieldValues = { out_dir: "/chosen/output", reference_library: "/lib", threads: 8 };
  const saved = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = (path, options) => {
    if (path === "/api/config/save") {
      saved.push(JSON.parse(options.body).values);
      return Promise.resolve(new Response(JSON.stringify({ path: "/u/config.toml", keyCount: 2 }), { status: 200, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(new Response("{}", { status: 200, headers: { "content-type": "application/json" } }));
  };
  try {
    state.uiMode = "advanced";
    assert.equal(commandContext().fieldValues.out_dir, "/chosen/output");

    state.uiMode = "basic";
    assert.equal(commandContext().fieldValues.out_dir, "");
    assert.equal(commandContext().fieldValues.threads, "");
    assert.equal(commandContext().configValues["paths.out_dir"], "");
    assert.equal(configDataSourceContext(control).fieldValues.output_directory, "");
    assert.equal(state.configValues["paths.out_dir"], "/chosen/output");
    assert.equal(state.fieldValues.out_dir, "/chosen/output");
    assert.deepEqual(saved, [], "reading Basic-mode contexts never saves the config");
    await saveConfig(control);
    assert.equal(Object.hasOwn(saved.at(-1), "output_directory"), false);
    assert.equal(saved.at(-1).reference_library, "/lib");
    state.uiMode = "advanced";
    assert.equal(commandContext().fieldValues.out_dir, "/chosen/output");

    await configSettingChanged("/fast/lib", control.settings.find((setting) => setting.key === "reference_library"), control);
    assert.deepEqual(state.workspaceMove?.setting, { controlID: "paths", key: "reference_library", from: "/lib" });
    assert.equal(state.configValues["paths.ref_path"], "/lib", "unchanged until the user answers");
    state.workspaceMove = null;
    state.fieldValues.reference_library = "/lib";
    await fieldValueChanged("/other/library", { id: "reference_library", kind: "path" });
    assert.equal(state.workspaceMove?.folder, "/other/library", "1087: bound folder controls ask too");
    assert.equal(state.fieldValues.reference_library, "/lib", "Cancel retains the bound folder");
    assert.equal(state.configValues["paths.ref_path"], "/lib");
    const libraryPage = { id: "datasets", title: "My Genomes", sections: [{ id: "paths", controls: [{ id: "reference_library", kind: "path", label: "Library" }] }] };
    for (const mode of ["basic", "advanced"]) {
      state.uiMode = mode;
      const html = renderPage(libraryPage);
      assert.match(html, /role="dialog"/, "1087: a bound path's pending choice is visible on the initiating page");
      for (const button of ["confirm", "setting-only", "cancel"]) {
        assert.match(html, new RegExp(`data-workspace-location-${button}`));
      }
    }
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("#3159 item 68: picker history failure cannot interrupt a committed bundle switch", async (t) => {
  resetState();
  state.networkSettings = { ...state.networkSettings, consent: "accepted", detectedCost: "unconstrained" };
  t.mock.method(globalThis.localStorage, "setItem", () => { throw new Error("storage full"); });
  t.mock.method(globalThis, "fetch", async (url) => Response.json(
    url === "/api/path/pick" ? { path: "/bundles/new" } : {},
  ));
  const { completeBundleInstall } = await import("../dist/web/src/client/operations-state.js");
  t.after(() => completeBundleInstall());
  let bootstrapped = false;
  await loadBundleFromPicker(async () => { bootstrapped = true; return true; });
  assert.equal(bootstrapped, true);
});

test("#3159 item 71: quiet actions forward Force Run Again", async (t) => {
  resetState();
  const bodies = [];
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    bodies.push(JSON.parse(init.body));
    const stream = setupStreamResponse();
    stream.write({ type: "complete", result: { exitCode: 0, command: "tool" } });
    stream.close();
    return stream.response;
  });
  for (const forceRerun of [true, false]) {
    await runAction({ title: "Quiet", quiet: true, command: { executable: "tool" } }, {}, actionReference,
      { forceRerun, prerequisitesChecked: true });
  }
  assert.equal(bodies[0].force, true);
  assert.equal(Object.hasOwn(bodies[1], "force"), false);
});

for (const disconnected of [false, true]) {
  test(`#3159 item 72: a failed post-run save is attempted only once and shown in Jobs (disconnected: ${disconnected})`, async (t) => {
    resetState();
    state.labels.terminalProcessErrorTitle = "Process error";
    let saves = 0;
    t.mock.method(globalThis, "fetch", async (url) => {
      if (url === "/api/state/save") {
        saves += 1;
        return Response.json({ error: "save failed" }, { status: 500 });
      }
      assert.equal(url, "/api/run/stream");
      const stream = setupStreamResponse();
      stream.write({ type: "complete", result: { exitCode: 0, command: "tool" } });
      if (disconnected) setImmediate(() => stream.error(new Error("connection dropped after complete")));
      else stream.close();
      return stream.response;
    });
    await assert.rejects(runAction({ title: "Run", command: { executable: "tool" }, afterSuccessSetFields: { sample: "done" } },
      {}, actionReference, { prerequisitesChecked: true }), /save failed/);
    assert.equal(saves, 1);
    const errors = state.terminalEntries.filter(entry => entry.kind === "error");
    assert.equal(errors.length, 1);
    assert.equal(errors[0].title, "Process error");
    assert.match(errors[0].body, /save failed/);
  });

  test(`#3159 item 72: a stale post-run save failure neither rejects nor appears in the replacement bundle (disconnected: ${disconnected})`, async (t) => {
    const { beginBundleSwitch } = await import("../dist/web/src/client/operations-state.js");
    const { streamCommand } = await import("../dist/web/src/client/operations-actions.js");
    resetState();
    const saving = Promise.withResolvers();
    const release = Promise.withResolvers();
    t.after(() => release.resolve());
    let saves = 0;
    t.mock.method(globalThis, "fetch", async (url) => {
      if (url === "/api/state/save") {
        saves += 1;
        saving.resolve();
        await release.promise;
        return Response.json({ error: "old bundle save failed" }, { status: 500 });
      }
      assert.equal(url, "/api/run/stream");
      const stream = setupStreamResponse();
      stream.write({ type: "complete", result: { exitCode: 0, command: "tool" } });
      if (disconnected) setImmediate(() => stream.error(new Error("connection dropped after complete")));
      else stream.close();
      return stream.response;
    });
    const outcome = streamCommand({ title: "Run", command: { executable: "tool" }, afterSuccessSetFields: { sample: "done" } },
      {}, "/api/run/stream", { action: actionReference }).then(
      value => ({ status: "fulfilled", value }), error => ({ status: "rejected", error }),
    );
    await saving.promise;
    const guard = beginBundleSwitch();
    guard.commit();
    Object.assign(state, {
      bundleRootPath: "/replacement", bundleGeneration: state.bundleGeneration + 1,
      terminalEntries: [], jobHistory: [], fieldValues: { sample: "replacement" },
    });
    guard.finish();
    release.resolve();
    assert.deepEqual(await outcome, { status: "fulfilled", value: null });
    assert.equal(saves, 1);
    assert.deepEqual(state.terminalEntries, []);
    assert.deepEqual(state.jobHistory, []);
    assert.deepEqual(state.fieldValues, { sample: "replacement" });
  });
}

 test("row action status keys include control identity", () => {
 const ref = {pageID:"p", sectionID:"s", actionID:"run"};
 assert.equal(actionStatusRefKey(ref), "p/s/run");
 assert.equal(actionStatusRefKey({...ref, controlID:"a"}), "p/s/a/run");
 assert.notEqual(actionStatusRefKey({...ref, controlID:"a"}), actionStatusRefKey({...ref, controlID:"b"}));
 });
