import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import test from "node:test";
import { mergeIconMaps, parseIconMapToml } from "../dist/shared/icon-map.js";
import { wgseIcons } from "../dist/web/src/client/wgse-icons.js";
import { localizationLabels, parseTomlStrings, parseTomlStringValue } from "../dist/shared/localization.js";
import {
  conditionMatches,
  displayCommand,
  evaluateNumeric,
  hydrateRows,
  isPrecheckReady,
  missingPlaceholders,
  parseFlatToml,
  serializeFlatToml,
} from "../dist/shared/rendering.js";

const englishCatalog = parseTomlStrings(readFileSync(new URL("../../resources/BuiltinStrings/strings.en.toml", import.meta.url), "utf8"));

test("parses flat localization TOML with comments and multiline values", () => {
  const table = parseTomlStrings(`
    "language.name" = "English" # translator hint
    key = """ 
first
second
"""
  `);
  assert.equal(table["language.name"], "English");
  assert.equal(table.key, "first\nsecond");
});

test("reads one localization TOML string without parsing the full table", () => {
  const value = parseTomlStringValue(`
    "language.name" = "English" # translator hint
    invalid trailing line without equals
  `, "language.name");

  assert.equal(value, "English");
});

test("rejects malformed trailing content in single-value TOML parsing", () => {
  const value = parseTomlStringValue(`
    "language.name" = "English" trailing junk
  `, "language.name");

  assert.equal(value, undefined);
});

test("single-value TOML boolean parsing follows TOML casing", () => {
  assert.equal(parseTomlStringValue(`ai_translated = true # metadata`, "ai_translated"), "true");
  assert.equal(parseTomlStringValue(`ai_translated = True`, "ai_translated"), undefined);
});

test("critical Bootstrap Icons stylesheet covers every WebUI and shipped bundle icon", () => {
  // Regression: the Web UI loads only the critical subset, so a bundle icon missing from it showed nothing.
  const iconNames = new Set();
  for (const iconMapPath of ["../../resources/BuiltinIconMap/iconmap.toml", "../../examples/WGSExtract/iconmap.toml"]) {
    const iconMap = parseIconMapToml(readFileSync(new URL(iconMapPath, import.meta.url), "utf8"));
    assert.ok(Object.keys(iconMap.bootstrap ?? {}).length > 0, `No Bootstrap icons found in ${iconMapPath}`);
    for (const name of Object.values(iconMap.bootstrap)) {
      iconNames.add(name);
    }
  }
  iconNames.add("copy");
  const criticalCSS = readFileSync(new URL("../web/vendor/bootstrap-icons/bootstrap-icons-critical.css", import.meta.url), "utf8");

  for (const iconName of iconNames) {
    assert.match(criticalCSS, new RegExp(`\\.bi-${iconName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}::before`));
  }
});

test("the bundle overrides a WGSE key without losing the other icons or emoji assignments", () => {
  const base = parseIconMapToml('[wgse]\nreads = "fastq"\nvariants = "vcf"\n[emoji]\nreads = "📄"');
  const bundle = parseIconMapToml('[wgse]\nreads = "basecall"');
  assert.deepEqual(mergeIconMaps(base, bundle), {
    wgse: { reads: "basecall", variants: "vcf" }, emoji: { reads: "📄" },
  });
});

test("all shipped WGSE icon mappings resolve to built SVGs and have an emoji fallback", () => {
  const sources = new URL("../../resources/BuiltinIcons/wgse/", import.meta.url);
  const files = readdirSync(sources).filter((name) => name.endsWith(".svg")).map((name) => name.slice(0, -4));
  assert.deepEqual(Object.keys(wgseIcons).sort(), files.sort());
  for (const file of ["../../resources/BuiltinIconMap/iconmap.toml", "../../examples/WGSExtract/iconmap.toml"]) {
    const map = parseIconMapToml(readFileSync(new URL(file, import.meta.url), "utf8"));
    for (const [key, name] of Object.entries(map.wgse ?? {})) {
      assert.ok(Object.hasOwn(wgseIcons, name), `${file}: ${key} points to missing ${name}.svg`);
      assert.ok(map.emoji?.[key], `${file}: ${key} has no emoji mapping`);
    }
  }
  for (const [name, svg] of Object.entries(wgseIcons)) {
    assert.match(svg, /^<svg\b[^>]*viewBox="0 0 24 24"[^>]*stroke="currentColor"/, `${name}: invalid themed SVG root`);
    for (const [, paint] of svg.matchAll(/\b(?:fill|stroke)="([^"]+)"/g)) {
      assert.ok(paint === "none" || paint === "currentColor", `${name}: hard-coded ${paint}`);
    }
  }
});

test("renders commands with required and optional placeholders", () => {
  const command = {
    executable: "tool",
    arguments: ["run", "{{input}}"],
    optionalArguments: [["--label", "{{label}}"], ["--missing", "{{missing}}"]],
  };
  const context = { fieldValues: { input: "file name.bam", label: "sample" }, checkedOptions: {}, configValues: {}, rowValues: {} };
  assert.deepEqual(missingPlaceholders(command, context), []);
  assert.equal(displayCommand(command, context), "tool run 'file name.bam' --label sample");
});

test("hydrates list rows from item values and templates", () => {
  const rows = hydrateRows({
    columns: [{ id: "name", title: "Name" }],
    rowTemplate: { id: "{{id}}", title: "{{name}}", values: { build: "{{build}}" }, status: "{{status}}" },
    items: [{ id: "hg38", name: "GRCh38", build: "GRCh38", status: "installed" }],
  });
  assert.deepEqual(rows, [
    { id: "hg38", title: "GRCh38", values: { build: "GRCh38" }, status: "installed", tags: [], tooltip: undefined },
  ]);
});

test("hydrates library row metadata from top-level datasource item fields", () => {
  const rows = hydrateRows({
    columns: [{ id: "name", title: "Name" }],
    rowTemplate: {
      id: "{{id}}",
      title: "{{name}}",
      values: { name: "{{name}}", code: "{{code}}" },
      status: "{{status}}",
      tags: [{ id: "recommended", title: "{{recommended}}", style: "primary" }],
      tooltip: "{{description}}",
    },
    items: [
      {
        id: "hg38",
        title: "GRCh38",
        status: "missing",
        tags: [{ id: "recommended", title: "Recommended", style: "primary" }],
        tooltip: "Reference genome",
        values: { name: "GRCh38", code: "hs38", recommended: "" },
      },
    ],
  });
  assert.equal(rows[0].status, "missing");
  assert.deepEqual(rows[0].tags, [{ id: "recommended", title: "Recommended", style: "primary" }]);
  assert.equal(rows[0].tooltip, "Reference genome");
  assert.equal(rows[0].values.code, "hs38");
});

test("evaluates numeric action conditions", () => {
  assert.equal(
    conditionMatches(
      { placeholder: "size", greaterThanOrEqual: "2 * 5" },
      { fieldValues: { size: "10" }, checkedOptions: {}, configValues: {}, rowValues: {} },
    ),
    true,
  );
});

test("evaluates disk precheck arithmetic expressions", () => {
  assert.equal(evaluateNumeric("1.5 * 6"), 9);
  assert.equal(evaluateNumeric("(2 + 3) * 4"), 20);
});

test("waits to run disk prechecks until source files are chosen", () => {
  const precheck = { diskSpaceGB: "{{fastq_r1.fileSizeGB}} * 8", diskSpacePath: "{{out_dir}}" };
  assert.equal(isPrecheckReady(precheck, { fieldValues: { out_dir: "/tmp/out" }, configValues: {} }), false);
  assert.equal(isPrecheckReady(precheck, { fieldValues: { fastq_r1: "/tmp/read1.fastq", out_dir: "" }, configValues: {} }), true);
});

test("round trips flat TOML config values", () => {
  const text = serializeFlatToml({ output_dir: "/tmp/out", quoted: 'a "value"' });
  assert.deepEqual({ ...parseFlatToml(text) }, { output_dir: "/tmp/out", quoted: 'a "value"' });
});

test("parses quoted TOML keys with separators safely", () => {
  const parsed = parseFlatToml('"a=b" = "value"\n"__proto__" = "safe"\n');
  assert.equal(Object.getPrototypeOf(parsed), null);
  assert.equal(parsed["a=b"], "value");
  assert.equal(parsed.__proto__, "safe");
});

test("renders setup status for settings bundles with and without setup steps", async () => {
  globalThis.localStorage = {
    getItem() {
      return null;
    },
    setItem() {},
  };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderSetupStatusSection } = await import("../dist/web/src/client/view/settings.js");
  const { renderSetupGlobalStatusBar, renderSetupPromptDialog, setupNeedsAttention } = await import("../dist/web/src/client/view/setup.js");
  Object.assign(state, createInitialState(), {
    manifest: {
      displayName: "WGSExtract",
      setup: {
        initialInstallSizeGB: 6,
        steps: [
          { id: "install", kind: "setupScript", label: "Install tool", toolName: "Example CLI", toolVersion: "v1.2.3" },
          { id: "check", kind: "pathTool", label: "Check path", toolVersion: "v9.0.0" },
        ],
      },
    },
    labels: {
      setupTitle: "Setup",
      setupRunButtonTitle: "Run Setup",
      setupRerunButtonTitle: "Rerun Setup",
      setupRunningTitle: "Running setup...",
      setupNoStepsTitle: "No setup needed.",
      setupStatusReadyTitle: "Ready to set up.",
      setupStatusOkTitle: "Setup completed.",
      setupStatusFailedTitle: "Setup failed.",
      setupInitialInstallSizeFormat: "Initial setup will install about %{size} GB.",
      setupDiskSpaceCheckingTitle: "Checking disk space.",
      setupStepPendingTitle: "Pending",
      setupStepRunningTitle: "Running",
      setupStepOkTitle: "OK",
      openBundleWorkspaceTitle: "Open Bundle Workspace",
      terminalCancelButtonTitle: "Cancel",
    },
    iconMap: {
      bootstrap: {
        folder: "folder",
        "play.fill": "play-fill",
      },
    },
    setupPreflight: {
      severity: "info",
      message: "Estimated 6.00 GB needed at WGSExtract (120 GB free).",
    },
    setupPreflightKey: JSON.stringify({
      precheck: { diskSpaceGB: "6", diskSpacePath: "{{bundleRoot}}" },
      bundleRootPath: "",
    }),
  });

  let html = renderSetupStatusSection();
  assert.match(html, /Ready to set up/);
  assert.match(html, /data-run-setup/);
  assert.match(html, /data-open-bundle-workspace/);
  assert.match(html, /Install tool/);
  assert.match(html, /Tool: Example CLI v1\.2\.3/);
  assert.match(html, /Version: v9\.0\.0/);
  assert.match(html, /class="setup-header-tool"/);
  assert.match(html, /Tool: Example CLI v1\.2\.3; Version: v9\.0\.0/);
  assert.doesNotMatch(html, /setup-step-tool/);
  assert.match(html, /Pending/);
  assert.equal(setupNeedsAttention(), true);
  assert.match(renderSetupGlobalStatusBar(), /data-setup-global-start/);
  assert.match(renderSetupGlobalStatusBar(), /Ready to set up/);
  state.setupPromptVisible = true;
  assert.match(renderSetupPromptDialog(), /role="alertdialog"/);
  assert.match(renderSetupPromptDialog(), /WGSExtract will probably not work properly/);
  assert.match(renderSetupPromptDialog(), /Initial setup will install about 6 GB\./);
  assert.match(renderSetupPromptDialog(), /Estimated 6\.00 GB needed at WGSExtract/);
  assert.match(renderSetupPromptDialog(), /Tool: Example CLI v1\.2\.3/);
  assert.match(renderSetupPromptDialog(), /<p class="setup-prompt-tool">Tool: Example CLI v1\.2\.3<\/p>/);
  assert.match(renderSetupPromptDialog(), /data-setup-prompt-run/);
  assert.doesNotMatch(renderSetupPromptDialog(), /data-setup-prompt-run disabled/);

  state.setupPreflight = {
    severity: "warning",
    message: "Need 6.00 GB free at WGSExtract, only 2.00 GB available.",
  };
  assert.match(renderSetupPromptDialog(), /setup-prompt-disk warning/);
  assert.match(renderSetupPromptDialog(), /data-setup-prompt-run disabled/);

  state.setupRun = { status: "running", currentStepID: "install", currentStepElapsedMs: 1250, results: [] };
  html = renderSetupStatusSection();
  assert.match(html, /Running setup/);
  assert.match(html, /setup-step running/);
  assert.match(html, /mini-spinner/);
  assert.match(html, /1s/);
  assert.doesNotMatch(html, /setup-step-status" aria-hidden="true">…/);

  state.setupRun = {
    status: "ok",
    currentStepID: null,
    results: [
      { id: "install", status: "ok", durationMs: 62_000 },
      { id: "check", status: "ok", durationMs: 900 },
    ],
  };
  html = renderSetupStatusSection();
  assert.match(html, /Setup completed/);
  assert.match(html, /Rerun Setup/);
  assert.match(html, /bi-play-fill/);
  // Once setup has run its steps start hidden behind the expand arrow.
  assert.match(html, /setup-status-card collapsed/);
  assert.match(html, /data-setup-toggle aria-expanded="false"/);
  assert.doesNotMatch(html, /setup-step-list/);
  state.setupExpanded = true;
  html = renderSetupStatusSection();
  assert.match(html, /data-setup-toggle aria-expanded="true"/);
  assert.match(html, /1m 2s/);
  assert.match(html, /0\.9s/);
  assert.equal((html.match(/OK/g) ?? []).length, 2);
  assert.equal(setupNeedsAttention(), false);
  assert.equal(renderSetupGlobalStatusBar(), "");

  state.setupRun = {
    status: "warning",
    currentStepID: null,
    results: [
      { id: "install", status: "ok" },
      { id: "check", status: "warning" },
    ],
  };
  html = renderSetupStatusSection();
  assert.match(html, /Rerun Setup/);
  assert.equal(setupNeedsAttention(), false);
  assert.equal(renderSetupGlobalStatusBar(), "");

  // When CLI runtime is ready without a recorded setupRun, suppress the Run Setup global banner
  // without fabricating setup step completion.
  state.setupRun = null;
  state.cliRuntimeReady = true;
  assert.equal(setupNeedsAttention(), false);
  assert.equal(renderSetupGlobalStatusBar(), "");
  html = renderSetupStatusSection();
  assert.match(html, /Run Setup/);
  assert.doesNotMatch(html, /Rerun Setup/);

  // A real failed setupRun still demands attention even when cliRuntimeReady is true.
  state.setupRun = { status: "failed", currentStepID: null, results: [] };
  assert.equal(setupNeedsAttention(), true);
  assert.match(renderSetupGlobalStatusBar(), /setup-global-banner/);
  state.cliRuntimeReady = false;

  state.manifest.setup.steps = [];
  state.setupRun = null;
  html = renderSetupStatusSection();
  assert.match(html, /No setup needed/);
  assert.doesNotMatch(html, /data-run-setup/);
});

test("renders sidebar update button with persistent download progress", async () => {
  globalThis.localStorage = {
    getItem() {
      return null;
    },
    setItem() {},
  };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderUpdateNavigationItem, renderUpdatePopover } = await import("../dist/web/src/client/view/update.js");
  const nextState = createInitialState();
  Object.assign(state, nextState, {
    applicationName: "WGSExtract",
    applicationVersion: "0.1.9",
    labels: localizationLabels(englishCatalog),
    update: {
      ...nextState.update,
      supported: true,
      status: "downloading",
      popoverVisible: true,
      currentVersion: "0.1.9",
      availableVersion: "0.1.10",
      percent: 42,
    },
  });

  const html = renderUpdateNavigationItem();
  assert.match(html, /data-update-toggle/);
  assert.match(html, /aria-controls="update-popover"/);
  assert.ok(html.includes(englishCatalog["app.update.downloadingTitle"]));
  assert.match(html, /42%/);
  assert.doesNotMatch(html, /data-update-popover/);

  const popoverHTML = renderUpdatePopover();
  assert.match(popoverHTML, /data-update-popover/);
  assert.match(popoverHTML, /data-update-surface/);
  assert.match(popoverHTML, /id="update-popover"/);
  assert.match(popoverHTML, /tabindex="-1"/);
  assert.match(popoverHTML, /0\.1\.9/);
  assert.match(popoverHTML, /0\.1\.10/);
  assert.match(popoverHTML, /width: 42%/);
});

test("#1793 renders a catalog English fallback even before a localized manifest loads", async () => {
  globalThis.localStorage = {
    getItem() {
      return null;
    },
    setItem() {},
  };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderUpdateNavigationItem } = await import("../dist/web/src/client/view/update.js");
  const nextState = createInitialState();
  Object.assign(state, nextState, {
    update: {
      ...nextState.update,
      supported: true,
      status: "checking",
    },
  });

  const html = renderUpdateNavigationItem();
  assert.match(html, /data-update-toggle/);
  assert.ok(html.includes(englishCatalog["app.update.checkingTitle"]));
});

test("labels update check failures distinctly from available updates", async () => {
  globalThis.localStorage = {
    getItem() {
      return null;
    },
    setItem() {},
  };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderUpdateNavigationItem, renderUpdatePopover } = await import("../dist/web/src/client/view/update.js");
  const nextState = createInitialState();
  Object.assign(state, nextState, {
    labels: localizationLabels(englishCatalog),
    update: {
      ...nextState.update,
      supported: true,
      status: "error",
      popoverVisible: true,
      currentVersion: "0.3.5",
      errorDetail: "Command gfc_update_check not allowed by ACL",
    },
  });

  const html = renderUpdateNavigationItem();
  assert.ok(html.includes(englishCatalog["app.update.checkFailed"]));
  assert.doesNotMatch(html, /Update available/);

  const popoverHTML = renderUpdatePopover();
  assert.ok(popoverHTML.includes(englishCatalog["app.update.checkFailed"]));
  assert.doesNotMatch(popoverHTML, /Update available/);
  // Version list should be suppressed when no available version is known.
  assert.doesNotMatch(popoverHTML, /update-version-list/);
  assert.doesNotMatch(popoverHTML, /Unknown/);
});

test("disabled action tooltips use localized missing input labels and keep action help", async () => {
  globalThis.localStorage = {
    getItem() {
      return null;
    },
    setItem() {},
  };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderActions } = await import("../dist/web/src/client/view/actions.js");
  Object.assign(state, createInitialState(), {
    manifest: {
      pages: [
        {
          sections: [
            {
              controls: [
                { id: "realign_bam", kind: "path", label: "Realigned BAM" },
                {
                  id: "wgs_settings",
                  kind: "configEditor",
                  label: "Settings",
                  settings: [
                    {
                      id: "ref_path",
                      key: "reference_library",
                      kind: "path",
                      label: "Reference Library",
                    },
                  ],
                },
              ],
            },
          ],
        },
      ],
    },
    labels: {
      actionMissingInputsFormat: "Missing: %{inputs}",
      actionUnavailableTitle: "Unavailable",
    },
  });

  const html = renderActions(
    [
      {
        id: "run",
        title: "Run",
        tooltip: "Run realignment with the selected inputs.",
        command: {
          executable: "tool",
          arguments: ["{{realign_bam}}", "{{reference_library}}"],
        },
      },
    ],
    { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} },
    { pageID: "realign", sectionID: "inputs" },
  );

  assert.match(html, /Run realignment with the selected inputs\./);
  assert.match(html, /Missing: Realigned BAM, Reference Library/);
  assert.doesNotMatch(html, /Missing: realign_bam/);
});

test("#1791: an icon-only action exposes its localized title without adding visible text", async () => {
  globalThis.localStorage = {
    getItem() {
      return null;
    },
    setItem() {},
  };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderActions } = await import("../dist/web/src/client/view/actions.js");
  Object.assign(state, createInitialState(), {
    manifest: { pages: [] },
    labels: {
      actionMissingInputsFormat: "Missing: %{inputs}",
      actionUnavailableTitle: "Unavailable",
    },
  });

  const invocations = new Map();
  const html = renderActions(
    [
      {
        id: "delete",
        title: 'Supprimer "ce fichier"',
        role: "primary",
        iconOnly: true,
        textIcon: "X",
        command: {
          executable: "tool",
          arguments: ["delete"],
        },
      },
    ],
    { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} },
    { pageID: "library", sectionID: "genomes", controlID: "genome_table" },
    true,
    invocations,
  );

  assert.match(html, /action-button primary compact icon-only/);
  assert.match(html, /aria-label="Supprimer &quot;ce fichier&quot;"/);
  const key = html.match(/data-action-key="([^"]+)"/)?.[1];
  assert.deepEqual(invocations.get(key)?.reference, {
    pageID: "library", sectionID: "genomes", controlID: "genome_table", actionID: "delete",
  });
  assert.doesNotMatch(html, /\bdata-action(?:-ref|-context)?=/);
  assert.match(html, /<span class="action-icon" aria-hidden="true">/);
  assert.doesNotMatch(html, />Supprimer/);
  assert.doesNotMatch(html, /<span><\/span>/);
});

test("a library list hides rows only Advanced uses in Basic, and tagged rows while its hide box is checked", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  const { hiddenRowTags, modeRows } = await import("../dist/web/src/client/view/library-list.js");
  const control = {
    id: "tools",
    kind: "libraryList",
    rowCommandsValue: "usedBy",
    hideRows: { label: "Hide built-in", tags: ["mandatory"] },
    rows: [
      { id: "samtools", values: { usedBy: "vcf info" }, tags: [{ id: "mandatory" }] },
      { id: "deepvariant", values: { usedBy: "call small --caller deepvariant" } },
      { id: "plain", values: { usedBy: "" } },
    ],
  };
  const manifest = { pages: [{ id: "vcf", sections: [{ id: "s", actions: [{ id: "info", command: { executable: "x", arguments: ["vcf", "info"] } }] }] }] };

  assert.deepEqual(modeRows(control, manifest, "basic").map((row) => row.id), ["samtools", "plain"]);
  assert.deepEqual(modeRows(control, manifest, "advanced").map((row) => row.id), ["samtools", "deepvariant", "plain"]);
  assert.deepEqual(hiddenRowTags(control, undefined), ["mandatory"]);
  assert.deepEqual(hiddenRowTags(control, false), []);
  assert.deepEqual(hiddenRowTags({ ...control, hideRows: { ...control.hideRows, checked: false } }, undefined), []);

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderLibraryList } = await import("../dist/web/src/client/view/library-list.js");
  const { localizeManifest } = await import("../dist/shared/localization.js");
  const localized = localizeManifest(
    {
      pages: [
        {
          id: "refs",
          sections: [
            {
              id: "s",
              controls: [
                {
                  id: "genomes",
                  label: "Genomes",
                  kind: "libraryList",
                  columns: [{ id: "name", title: "Name" }],
                  hideRows: {
                    label: "hide.label",
                    tooltip: "hide.tooltip",
                    tags: ["alt-site"],
                    checked: true,
                    advancedOnly: true,
                  },
                  rows: [
                    { id: "primary", title: "Primary", values: { name: "Primary" } },
                    { id: "alt", title: "Alt", values: { name: "Alt" }, tags: [{ id: "alt-site", title: "Alt site" }] },
                  ],
                },
              ],
            },
          ],
        },
      ],
    },
    { "hide.label": "Hide alt-site versions", "hide.tooltip": "Original mirror explanation" }
  );
  const localizedControl = localized.pages[0].sections[0].controls[0];
  assert.equal(localizedControl.hideRows.label, "Hide alt-site versions");
  assert.equal(localizedControl.hideRows.tooltip, "Original mirror explanation");

  Object.assign(state, createInitialState(), { uiMode: "basic" });
  const basicHtml = renderLibraryList(localizedControl, {}, { pageID: "refs", sectionID: "s" });
  assert.doesNotMatch(basicHtml, /data-library-hide-rows/);
  assert.match(basicHtml, /Alt/);

  Object.assign(state, createInitialState(), { uiMode: "advanced" });
  const advancedHtml = renderLibraryList(localizedControl, {}, { pageID: "refs", sectionID: "s" });
  assert.match(advancedHtml, /data-library-hide-rows/);
  assert.match(advancedHtml, /Original mirror explanation/);
  assert.doesNotMatch(advancedHtml, />Alt</);
});

test("an action keeps other pages' library lists cached unless it is in their command family", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { commandFamily, invalidateAfterAction, invalidateAfterFieldChange } = await import("../dist/web/src/client/list-cache.js");
  const list = (id, args) => ({ id, kind: "libraryList", dataSource: { path: "run.sh", arguments: args } });
  const reset = () => {
    Object.assign(state, createInitialState(), {
      manifest: {
        pages: [
          { id: "tools", sections: [{ id: "s", controls: [list("tools", ["--json", "tools", "list"])] }] },
          { id: "genomes", sections: [{ id: "s", controls: [list("genomes", ["--json", "ref", "library", "--list", "{{ref_path}}"])] }] },
          { id: "vcf", sections: [{ id: "s", controls: [{ id: "callers", kind: "dropdown", dataSource: { path: "x" } }] }] },
        ],
      },
    });
    for (const key of ["control:tools", "control:genomes", "control:callers"]) state.dataSourcePayloads.set(key, {});
  };
  const cached = () => [...state.dataSourcePayloads.keys()].sort();

  assert.equal(commandFamily(["--json", "tools", "list"]), "tools");
  reset();
  invalidateAfterAction({ id: "call", command: { executable: "x", arguments: ["call", "all"] } }, "vcf");
  assert.deepEqual(cached(), ["control:genomes", "control:tools"]);
  reset();
  invalidateAfterAction({ id: "install", command: { executable: "x", arguments: ["tools", "install", "gatk"] } }, "vcf");
  assert.deepEqual(cached(), ["control:genomes"]);
  reset();
  invalidateAfterAction({ id: "index", command: { executable: "x", arguments: ["ref", "index"] } }, "tools");
  assert.deepEqual(cached(), []);
  reset();
  invalidateAfterAction({ id: "chip", command: { executable: "x", arguments: ["microarray", "--ref", "r"], optionalArguments: [["--download"]] } }, "vcf");
  assert.deepEqual(cached(), []);
  // Microarray's Downloads checkbox puts --download in through a placeholder: ticked, it drops every list.
  const chip = { id: "chip", command: { executable: "x", arguments: ["microarray"], optionalArguments: [["{{microarray_download}}"]] } };
  reset();
  invalidateAfterAction(chip, "vcf", { checkedOptions: { microarray_download: "--download" } });
  assert.deepEqual(cached(), []);
  reset();
  invalidateAfterAction(chip, "vcf", { checkedOptions: { microarray_download: "" } });
  assert.deepEqual(cached(), ["control:genomes", "control:tools"]);
  reset();
  invalidateAfterFieldChange(["ref_path"]);
  assert.deepEqual(cached(), ["control:tools"]);
  // Placeholders are read as interpolation reads them: spaces and a config. prefix still name the field.
  for (const placeholder of ["{{ ref_path }}", "{{config.ref_path}}", "{{ref_path.all}}"]) {
    reset();
    state.manifest.pages[1].sections[0].controls[0].dataSource.arguments = ["--json", "ref", "library", "--list", placeholder];
    invalidateAfterFieldChange(["ref_path"]);
    assert.deepEqual(cached(), ["control:tools"], placeholder);
  }
  reset();
  invalidateAfterFieldChange(["ref"]);
  assert.deepEqual(cached(), ["control:genomes", "control:tools"]);
});

test("renders genome build values as colorful library table pills", async () => {
  globalThis.localStorage = {
    getItem() {
      return null;
    },
    setItem() {},
  };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderRowCell } = await import("../dist/web/src/client/view/library-list.js");
  Object.assign(state, createInitialState(), { labels: {} });

  assert.match(
    renderRowCell({ id: "hg19", values: { build: "37" } }, { id: "build", title: "Build" }),
    /<span class="pill build primary">37<\/span>/,
  );
  assert.match(
    renderRowCell({ id: "hg38", values: { build: "38" } }, { id: "build", title: "Build" }),
    /<span class="pill build success">38<\/span>/,
  );
  assert.match(
    renderRowCell({ id: "both", values: { build: "37 / 38" } }, { id: "build", title: "Build" }),
    /<span class="pill build secondary">37 \/ 38<\/span>/,
  );
  assert.match(
    renderRowCell({ id: "hs37d5", values: { tag: "1K37g" } }, { id: "tag", title: "Tag" }),
    /<span class="pill build primary">1K37g<\/span>/,
  );
  assert.match(
    renderRowCell({ id: "hs38", values: { tag: "1K38h" } }, { id: "tag", title: "Tag" }),
    /<span class="pill build success">1K38h<\/span>/,
  );
  assert.match(
    renderRowCell({ id: "t2t", values: { tag: "T2T CHM13" } }, { id: "tag", title: "Tag" }),
    /<span class="pill build warning">T2T CHM13<\/span>/,
  );
  assert.match(
    renderRowCell({ id: "pr1", values: { tag: "T2T PR1" } }, { id: "tag", title: "Tag" }),
    /<span class="pill build warning">T2T PR1<\/span>/,
  );
  assert.match(
    renderRowCell({ id: "hg002", values: { tag: "T2T HG002" } }, { id: "tag", title: "Tag" }),
    /<span class="pill build warning">T2T HG002<\/span>/,
  );
  assert.match(
    renderRowCell({ id: "custom", values: { build: "MyBuild42" } }, { id: "build", title: "Build" }),
    /<span class="pill build secondary">MyBuild42<\/span>/,
  );
  assert.equal(
    renderRowCell({ id: "empty", values: { build: "   " } }, { id: "build", title: "Build" }),
    "<div></div>",
  );
  const namedWithTooltip = renderRowCell(
    { id: "ybrowse", title: "yBrowse Y-SNPs", status: "installed", tooltip: "Source: https://ybrowse.org/\nLicense: CC BY-SA" },
    { id: "name", title: "Resource" },
  );
  assert.match(namedWithTooltip, /class="row-name-tooltip" tabindex="0" data-tooltip="Source: https:\/\/ybrowse\.org\/&#10;|Source: https:\/\/ybrowse\.org\//);
  assert.match(namedWithTooltip, />yBrowse Y-SNPs<\/span>/);
  const namedWithoutTooltip = renderRowCell(
    { id: "plain", title: "Plain Item" },
    { id: "name", title: "Resource" },
  );
  assert.equal(namedWithoutTooltip, "<div>Plain Item</div>");
});

test("path text fields stay left-to-right in RTL locales", async () => {
  globalThis.localStorage = {
    getItem() {
      return null;
    },
    setItem() {},
  };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderConfigEditor } = await import("../dist/web/src/client/view/config-editor.js");
  const { renderTextControl } = await import("../dist/web/src/client/view/controls.js");
  Object.assign(state, createInitialState(), {
    labels: {
      layoutDirection: "rtl",
      chooseButtonTitle: "Choose...",
      loadButtonTitle: "Load",
      saveButtonTitle: "Save",
      settingsFileLabel: "Settings file",
    },
    configFilePaths: {
      settings: "/tmp/config.toml",
    },
    configValues: {
      "settings.output_dir": "/tmp/output",
    },
  });

  const pathControlHTML = renderTextControl({ id: "input_bam", kind: "path", label: "Input BAM", value: "/tmp/input.bam" });
  const textControlHTML = renderTextControl({ id: "sample_name", kind: "text", label: "Sample", value: "NA12878" });
  const configHTML = renderConfigEditor({
    id: "settings",
    kind: "configEditor",
    label: "Settings",
    configFile: { path: "/tmp/config.toml" },
    settings: [{ id: "output_dir", kind: "path", label: "Output directory" }],
  });

  assert.match(pathControlHTML, /class="path-input" dir="ltr"/);
  assert.doesNotMatch(textControlHTML, /dir="ltr"/);
  assert.match(configHTML, /class="mono path-input" dir="ltr"/);
  assert.match(configHTML, /class="path-input" dir="ltr"/);
});

test("config editor names its settings file once, with the control's label", async () => {
  // Regression: the Settings page read "WGS Extract Settings File Settings File".
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderConfigEditor } = await import("../dist/web/src/client/view/config-editor.js");
  Object.assign(state, createInitialState(), {
    labels: { loadButtonTitle: "Load", saveButtonTitle: "Save", settingsFileLabel: "Settings File" },
  });

  const html = renderConfigEditor({
    id: "wgs_settings",
    kind: "configEditor",
    label: "WGS Extract Settings File",
    configFile: { path: "/tmp/config.toml" },
    settings: [],
  });
  const text = html.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ");

  assert.match(text, /WGS Extract Settings File/);
  assert.doesNotMatch(text, /Settings File\s+Settings File/);
  assert.equal(text.match(/Settings File/g)?.length, 1);
});

test("a lone checkbox named like its group shows its name once", async () => {
  // Regression: optional checkboxes showed the same text as a heading above and beside the box.
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderCheckboxGroup } = await import("../dist/web/src/client/view/checkbox-group.js");
  Object.assign(state, createInitialState());
  const visibleText = (html) => html.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();

  const lone = renderCheckboxGroup({
    id: "extract_poz",
    kind: "checkboxGroup",
    label: "Restrict Y BAM to Poz regions",
    tooltip: "Only Poz regions.",
    options: [{ id: "--poz", title: "Restrict Y BAM to Poz regions" }],
  });
  assert.equal(visibleText(lone).match(/Restrict Y BAM to Poz regions/g)?.length, 1);
  assert.match(lone, /data-tooltip="Only Poz regions\."/);
  assert.match(lone, /data-check-group="extract_poz" value="--poz"/);

  const named = renderCheckboxGroup({
    id: "formats",
    kind: "checkboxGroup",
    label: "Formats",
    options: [{ id: "23andme", title: "23andMe v5" }],
  });
  assert.match(visibleText(named), /^Formats 23andMe v5$/);
});

test("a checkbox option disabled by its section's status keeps its choice while the status reloads", async () => {
  // Review of #650: a field change reloads `ref status`; meanwhile a ticked 2M must not drop out of Generate,
  // options a control's own data source supplies are filtered too, and the disabled option's tooltip is focusable.
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderSection } = await import("../dist/web/src/client/view/page.js");
  const option = (id) => ({
    id, title: id, disabledWhen: [{ placeholder: "library.aadrInstalled", notEquals: "true" }], disabledTooltip: "Install it first.",
  });
  const section = {
    id: "formats-section",
    dataSource: { path: "scripts/library-state.sh" },
    controls: [
      { id: "formats", kind: "checkboxGroup", label: "Formats", options: [{ id: "a", title: "A" }, option("b")] },
      { id: "extra", kind: "checkboxGroup", label: "Extra", dataSource: { path: "scripts/extra.sh" }, options: [] },
    ],
    actions: [{ id: "run", title: "Run", command: { executable: "tool", arguments: ["{{formats}}", "{{extra}}"] } }],
  };
  const page = { id: "page", title: "Page", sections: [section] };
  Object.assign(state, createInitialState(), {
    labels: {}, manifest: { id: "demo", pages: [page] },
    checkedOptions: { formats: new Set(["a", "b"]), extra: new Set(["c"]) },
  });
  state.dataSourcePayloads.set("control:extra", { options: [option("c")] });
  const render = () => {
    const invocations = new Map();
    const html = renderSection(section, page, invocations);
    const key = html.match(/data-action-key="([^"]+)"/)?.[1];
    const { checkedOptions } = invocations.get(key).context;
    return { html, formats: [checkedOptions.formats, checkedOptions.extra] };
  };

  state.loadingDataSources.add("section:formats-section");
  const { html, formats } = render();
  assert.deepEqual(formats, ["a", ""], "unknown status: b and the data source's c are disabled");
  assert.match(html, /class="disabled" data-tooltip="Install it first\." tabindex="0"/);

  state.loadingDataSources.delete("section:formats-section");
  state.dataSourcePayloads.set("section:formats-section", { values: { "library.aadrInstalled": "true" } });
  assert.deepEqual(render().formats, ["a,b", "c"]);

  state.dataSourcePayloads.delete("section:formats-section");
  state.loadingDataSources.add("section:formats-section");
  assert.deepEqual(render().formats, ["a,b", "c"], "a reload keeps the last status");
  state.loadingDataSources.clear();
  state.dataSourcePayloads.clear();
});

test("a dropdown option its section's values rule out is greyed out with the reason", async () => {
  // Extract: RAW's target build: a build no installed liftOver chain reaches can't be chosen, and says why.
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderSection } = await import("../dist/web/src/client/view/page.js");
  const target = (id) => ({
    id, title: `Build ${id}`, disabledWhen: [{ placeholder: `liftover.${id}Available`, equals: "false" }], disabledTooltip: "No chain here.",
  });
  const section = {
    id: "liftover-section",
    dataSource: { path: "scripts/targets.sh" },
    controls: [{ id: "target", kind: "dropdown", label: "Target", value: "38", options: [target("36"), target("38")] }],
    actions: [{ id: "run", title: "Run", command: { executable: "tool", arguments: ["--target", "{{target}}"] } }],
  };
  const page = { id: "page", title: "Page", sections: [section] };
  Object.assign(state, createInitialState(), { labels: {}, manifest: { id: "demo", pages: [page] } });

  // Before the values load, every option stays available.
  state.loadingDataSources.add("section:liftover-section");
  assert.doesNotMatch(renderSection(section, page), /disabled/);

  state.loadingDataSources.delete("section:liftover-section");
  state.dataSourcePayloads.set("section:liftover-section", { values: { "liftover.36Available": "false", "liftover.38Available": "true" } });
  const html = renderSection(section, page);
  assert.match(html, /<option value="36"\s+disabled title="No chain here\.">Build 36<\/option>/);
  assert.match(html, /<option value="38" selected>Build 38<\/option>/);

  // Review of #1866: a chosen build that becomes disabled (the input is already on it) is replaced, on screen and in
  // the command, by the first one still enabled.
  state.dataSourcePayloads.set("section:liftover-section", { values: { "liftover.36Available": "true", "liftover.38Available": "false" } });
  const invocations = new Map();
  const replaced = renderSection(section, page, invocations);
  assert.match(replaced, /<option value="36" selected>Build 36<\/option>/);
  const key = replaced.match(/data-action-key="([^"]+)"/)?.[1];
  assert.equal(invocations.get(key).context.fieldValues.target, "36");
  state.dataSourcePayloads.clear();
});

test("a control's help shows only in its info tooltip, not also as a native title", async () => {
  // Regression: hovering an info circle on Windows showed the app's tooltip and an unwrapped native one.
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };

  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderControl } = await import("../dist/web/src/client/view/controls.js");
  const { renderBundleHeader } = await import("../dist/web/src/client/view/shell.js");
  Object.assign(state, createInitialState(), {
    labels: { chooseButtonTitle: "Choose..." },
    manifest: { id: "demo", displayName: "Demo", summary: "Demo bundle summary.", pages: [] },
  });

  const control = renderControl(
    { id: "sample", kind: "text", label: "Sample", tooltip: "Sample name help." },
    { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} },
    { pageID: "page", sectionID: "section" },
  );
  const header = renderBundleHeader();

  assert.equal(control.match(/data-tooltip="Sample name help\."/g)?.length, 1);
  assert.doesNotMatch(control, /\stitle="Sample name help\./);
  assert.equal(header.match(/data-tooltip="Demo bundle summary\."/g)?.length, 1);
  assert.doesNotMatch(header, /\stitle="Demo bundle summary\./);
});

test("path fields show workspace paths as {{bundleWorkspace}}", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };

  const workspace = "/home/me/wgsextract-gui/BundleWorkspaces/wgs-extract";
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderConfigEditor } = await import("../dist/web/src/client/view/config-editor.js");
  const { renderTextControl } = await import("../dist/web/src/client/view/controls.js");
  Object.assign(state, createInitialState(), {
    bundleRootPath: workspace,
    labels: { chooseButtonTitle: "Choose...", loadButtonTitle: "Load", saveButtonTitle: "Save" },
    fieldValues: { out_dir: `${workspace}/output`, other_dir: "/data/genomes", sample: `${workspace}/output` },
    configFilePaths: { wgs_settings: `${workspace}/settings/config.toml` },
    configValues: { "wgs_settings.ref_path": `${workspace}/reference` },
  });

  const pathField = renderTextControl({ id: "out_dir", kind: "path", label: "Output Directory" });
  const outsideField = renderTextControl({ id: "other_dir", kind: "path", label: "Genomes" });
  const textField = renderTextControl({ id: "sample", kind: "text", label: "Sample" });
  const config = renderConfigEditor({
    id: "wgs_settings",
    kind: "configEditor",
    label: "WGS Extract Settings File",
    configFile: { path: "{{bundleWorkspace}}/settings/config.toml" },
    settings: [{ id: "ref_path", kind: "path", label: "Reference Library" }],
  });

  assert.match(pathField, /value="\{\{bundleWorkspace\}\}\/output"/);
  assert.match(outsideField, /value="\/data\/genomes"/);
  assert.match(textField, new RegExp(`value="${workspace}/output"`));
  assert.match(config, /value="\{\{bundleWorkspace\}\}\/settings\/config.toml"/);
  assert.match(config, /value="\{\{bundleWorkspace\}\}\/reference"/);
  assert.doesNotMatch(config, new RegExp(`value="${workspace}`));
});

test("renders the Basic / Advanced switch as a radio group with only the current mode checked", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderUIModeSwitch } = await import("../dist/web/src/client/view/shell.js");
  Object.assign(state, createInitialState(), { labels: { uiModeBasicLabel: "Basic", uiModeAdvancedLabel: "Advanced" } });

  assert.equal(state.uiMode, "basic");
  let html = renderUIModeSwitch();
  assert.match(html, /role="radiogroup"/);
  assert.match(html, /data-ui-mode="basic"[^>]*>Basic</);
  assert.match(html, /aria-checked="true"[^>]*\s+data-ui-mode="basic"/);
  assert.match(html, /aria-checked="false"[^>]*\s+data-ui-mode="advanced"/);

  state.uiMode = "advanced";
  html = renderUIModeSwitch();
  assert.match(html, /aria-checked="false"[^>]*\s+data-ui-mode="basic"/);
  assert.match(html, /aria-checked="true"[^>]*\s+data-ui-mode="advanced"/);
});

test("renders a rows-layout checkbox group under category headings, with advanced options only in Advanced", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderCheckboxGroup } = await import("../dist/web/src/client/view/checkbox-group.js");
  const { renderDropdownControl } = await import("../dist/web/src/client/view/controls.js");
  Object.assign(state, createInitialState(), { labels: {} });
  const control = {
    id: "formats",
    kind: "checkboxGroup",
    label: "Formats",
    layout: "rows",
    options: [
      { id: "all", title: "v3", group: "Combined", category: "WGSE", selected: true },
      { id: "23andme_v3", title: "v3", group: "23andMe", category: "Consumer Tests" },
      { id: "23andme_api", title: "API", group: "23andMe", category: "Consumer Tests" },
      { id: "myheritage_gsa", title: "GSA 2025 (marker-only)", group: "MyHeritage", category: "Consumer Tests", advancedOnly: true },
    ],
  };

  let html = renderCheckboxGroup(control);
  assert.match(html, /<h4>WGSE<\/h4>[\s\S]*option-row-title">Combined<[\s\S]*<h4>Consumer Tests<\/h4>[\s\S]*option-row-title">23andMe</);
  assert.match(html, /value="all"[^>]* checked/);
  assert.match(html, /value="23andme_api"/);
  assert.doesNotMatch(html, /myheritage_gsa|MyHeritage/);

  state.uiMode = "advanced";
  html = renderCheckboxGroup(control);
  assert.match(html, /option-row-title">MyHeritage<[\s\S]*option-columns wide[\s\S]*value="myheritage_gsa"/);

  const dropdown = renderDropdownControl({ id: "ref_fasta", kind: "dropdown", label: "Reference Genome", options: [], emptyText: "None loaded. See Library page to add." });
  assert.match(dropdown, /<option value="" selected disabled>None loaded\. See Library page to add\.<\/option>/);
});

test("rows-layout category and group headings show the tooltips their options give", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderCheckboxGroup } = await import("../dist/web/src/client/view/checkbox-group.js");
  Object.assign(state, createInitialState(), { labels: {} });
  const options = [
    { id: "23andme_v3", title: "v3", group: "23andMe", category: "Consumer Tests", categoryTooltip: "Generate RAW files." },
    { id: "aadr_ho", title: "HOv1", group: "AADR", category: "Reich Lab" },
    { id: "aadr_1240k", title: "1240K", group: "AADR", category: "Reich Lab", groupTooltip: "Each is a superset.", categoryTooltip: "PLINK + EIGENSTRAT." },
  ];

  let html = renderCheckboxGroup({ id: "formats", kind: "checkboxGroup", label: "Formats", layout: "rows", options });
  assert.match(html, /<h4>Consumer Tests<span class="tooltip"[^>]*data-tooltip="Generate RAW files\.">i<\/span><\/h4>/);
  assert.match(html, /<h4>Reich Lab<span class="tooltip"[^>]*data-tooltip="PLINK \+ EIGENSTRAT\.">i<\/span><\/h4>/);
  assert.match(html, /option-row-title">AADR<span class="tooltip"[^>]*data-tooltip="Each is a superset\.">i<\/span><\/span>/);
  assert.match(html, /option-row-title">23andMe<\/span>/);

  html = renderCheckboxGroup({ id: "formats", kind: "checkboxGroup", label: "Formats", options });
  assert.match(html, /<h4>AADR<span class="tooltip"[^>]*data-tooltip="Each is a superset\.">i<\/span><\/h4>/);
  assert.match(html, /<h4>23andMe<\/h4>/);
});

test("#1975 Advanced opens sections with filled inputs unless explicitly collapsed", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { isSectionExpanded } = await import("../dist/web/src/client/section-expansion.js");
  const { selectDefaultDataSourceOption } = await import("../dist/web/src/client/operations-data.js");
  Object.assign(state, createInitialState());
  const plain = { id: "plain", title: "Plain", controls: [{ kind: "dropdown", id: "reference" }] };
  const inputs = { id: "inputs", title: "Inputs", collapsible: false };
  const open = { id: "open", title: "Open", collapsible: "open" };
  const child = { id: "child", subsection: true, controls: [{ kind: "text", id: "sample", value: "Default sample" }] };
  const page = { id: "p", title: "P", sections: [plain, child, inputs, open] };

  state.uiMode = "basic";
  assert.equal(isSectionExpanded(page, plain), true);

  state.uiMode = "advanced";
  state.fieldValues.sample = "Default sample";
  selectDefaultDataSourceOption("control:reference", { options: [{ id: "First available", selected: true }] });
  assert.equal(isSectionExpanded(page, plain), false);
  assert.equal(isSectionExpanded(page, inputs), true);
  assert.equal(isSectionExpanded(page, open), true);

  state.fieldValues.sample = "My sample";
  assert.equal(isSectionExpanded(page, plain), true);
  state.fieldValues.sample = "";
  assert.equal(isSectionExpanded(page, plain), true, "clearing an input does not close its section mid-edit");
  state.sectionExpansion["p/plain"] = false;
  assert.equal(isSectionExpanded(page, plain), false);
});

test("workspace split's collapsed settings sections reopen with the shared section toggle", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderSection } = await import("../dist/web/src/client/view/page.js");
  const section = {
    id: "dependency-checks", title: "Dependency Checks", collapsed: true,
    controls: [{ id: "probe", kind: "text", label: "Probe setting" }],
  };
  const page = { id: "settings", title: "Settings", sections: [section] };
  Object.assign(state, createInitialState(), { labels: {}, manifest: { id: "demo", pages: [page] } });

  state.uiMode = "basic";
  const closed = renderSection(section, page);
  assert.match(closed, /aria-expanded="false"/);
  assert.doesNotMatch(closed, /Probe setting/);
  state.toggledSections.add("settings/dependency-checks");
  state.sectionExpansion["settings/dependency-checks"] = true;
  for (const mode of ["basic", "advanced"]) {
    state.uiMode = mode;
    const opened = renderSection(section, page);
    assert.match(opened, /aria-expanded="true"/);
    assert.match(opened, /Probe setting/);
  }
});
