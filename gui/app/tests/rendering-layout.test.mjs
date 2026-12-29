import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parseIconMapToml } from "../dist/shared/icon-map.js";
import { parseJsonWithComments } from "../dist/shared/json-comments.js";
import { localizationLabels, localizeManifest, parseTomlStrings } from "../dist/shared/localization.js";
import { visibleActions } from "../dist/shared/ui-mode.js";
import { loadManifestFromRoot } from "./manifest-fixture.mjs";

let cachedClientView;
const wgsExtractRoot = new URL("../../examples/WGSExtract/", import.meta.url);
let cachedWgsExtractManifest;
const cachedLocaleLabels = new Map();

function loadWgsExtractManifest() {
  cachedWgsExtractManifest ??= loadManifestFromRoot(fileURLToPath(wgsExtractRoot));
  return cachedWgsExtractManifest;
}

function loadBuiltinLabels(locale) {
  let labels = cachedLocaleLabels.get(locale);
  if (!labels) {
    const table = parseTomlStrings(readFileSync(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url), "utf8"));
    labels = localizationLabels(table);
    cachedLocaleLabels.set(locale, labels);
  }
  return labels;
}

async function clientView() {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  if (!cachedClientView) {
    const [
      { createInitialState, state },
      actions,
      checkboxGroup,
      controls,
      libraryList,
      page,
      settings,
      shell,
      terminal,
    ] = await Promise.all([
      import("../dist/web/src/client/state.js"),
      import("../dist/web/src/client/view/actions.js"),
      import("../dist/web/src/client/view/checkbox-group.js"),
      import("../dist/web/src/client/view/controls.js"),
      import("../dist/web/src/client/view/library-list.js"),
      import("../dist/web/src/client/view/page.js"),
      import("../dist/web/src/client/view/settings.js"),
      import("../dist/web/src/client/view/shell.js"),
      import("../dist/web/src/client/terminal.js"),
    ]);
    cachedClientView = {
      createInitialState,
      view: {
        state,
        ...actions,
        ...checkboxGroup,
        ...controls,
        ...libraryList,
        ...page,
        ...settings,
        ...shell,
        ...terminal,
      },
    };
  }
  Object.assign(cachedClientView.view.state, cachedClientView.createInitialState(), { labels: { chooseButtonTitle: "Choose..." } });
  return cachedClientView.view;
}

test("every WGSExtract page and titled section has a platform-mode icon", () => {
  // UI audit: Workflows and several Advanced sections unexpectedly fell back to emoji.
  const bundle = new URL("../../examples/WGSExtract/", import.meta.url);
  const { bootstrap, wgse } = parseIconMapToml(readFileSync(new URL("iconmap.toml", bundle), "utf8"));
  const missing = [];
  for (const file of readdirSync(new URL("pages/", bundle))) {
    const page = parseJsonWithComments(readFileSync(new URL(`pages/${file}`, bundle), "utf8"));
    for (const item of [page, ...(page.sections ?? []).filter((section) => section.title && !section.pageLink)]) {
      if (!wgse[item.iconName] && !bootstrap[item.iconName]) {
        missing.push(`${page.id}/${item.id}`);
      }
    }
  }
  assert.deepEqual(missing, []);
});

test("domain icons use the shipped SVG in platform mode without replacing generic icons or emoji", async () => {
  const { state, renderCheckboxGroup } = await clientView();
  const { renderIcon } = await import("../dist/web/src/client/model.js");
  state.iconMap = parseIconMapToml(`
[wgse]
cnv = "cnv"
external = "<script>not an icon</script>"
[bootstrap]
settings = "gear"
external = "file-text"
[emoji]
cnv = "📊"
`);
  const control = { id: "calls", kind: "checkboxGroup", options: [{ id: "cnv", title: "Copy number", iconName: "cnv" }] };
  const rendered = renderCheckboxGroup(control);
  assert.match(rendered, /<svg[^>]+aria-hidden="true"[^>]*>.*<\/svg><\/span><span>Copy number<\/span>/);
  assert.match(renderIcon("settings", null, ""), /bi-gear/);
  assert.match(renderIcon("external", null, ""), /bi-file-text/);
  state.iconSet = "emoji";
  assert.match(renderCheckboxGroup(control), /emoji-icon[^>]*>📊<\/span>/);
  assert.doesNotMatch(renderCheckboxGroup(control), /<svg/);
});

test("a section with only actions has no blank header or controls band", async () => {
  // UI audit: BAM "Info Commands" and Extract "Subset" showed an empty band above their buttons.
  const { state, renderSection } = await clientView();
  const section = { id: "commands", title: "Commands", actions: [{ id: "run", title: "Run", command: { executable: "tool" } }] };
  const untitled = { id: "formats", subsection: true, controls: [{ id: "name", kind: "text", label: "Name" }] };
  const page = { id: "page", title: "Page", sections: [section, untitled] };
  state.manifest = { id: "demo", pages: [page] };

  const commands = renderSection(section, page);
  assert.match(commands, /data-action-id="run"/);
  assert.doesNotMatch(commands, /class="controls"/);
  assert.doesNotMatch(renderSection(untitled, page), /section-header/);
});

test("a section action placed after a control shows right after it, and below the controls while it is hidden", async () => {
  // Owner request: My Genomes' entry details (Add a File, then Add File) start the Entry Files pane, above the list.
  const { state, renderSection } = await clientView();
  const section = {
    id: "entry",
    title: "Entry",
    controls: [
      { id: "add_file", kind: "text", label: "Add a File", visibleWhen: [{ placeholder: "view", notEquals: "Singlets" }] },
      { id: "name", kind: "text", label: "New Name" },
      { id: "files", kind: "text", label: "Files" },
    ],
    actions: [
      { id: "add", title: "Add File", afterControl: "add_file", command: { executable: "tool" } },
      { id: "close", title: "Close", setFields: { view: "" } },
    ],
  };
  const page = { id: "page", title: "Page", sections: [section] };
  state.manifest = { id: "demo", pages: [page] };

  const order = (html) => [...html.matchAll(/data-(?:field|action)-id="([^"]+)"/g)].map((match) => match[1])
    .filter((id, index, ids) => ids.indexOf(id) === index);
  state.fieldValues = { view: "AB12345" };
  assert.deepEqual(order(renderSection(section, page)), ["add_file", "add", "name", "files", "close"]);
  state.fieldValues = { view: "Singlets" };
  assert.deepEqual(order(renderSection(section, page)), ["name", "files", "add", "close"]);
});

test("#1974: action estimates show units and speak the approximate duration in the app language", async () => {
  const { state, renderActions } = await clientView();
  for (const [locale, minutes, visible, spoken] of [
    ["en", 30, "≈ 30 min", "Estimated time: about 30 minutes"],
    ["en", 120, "≈ 2 h", "Estimated time: about 2 hours"],
    ["fr", 90, "≈ 1 h 30 min", "Durée estimée : environ 1 heure et 30 minutes"],
  ]) {
    state.localizationCode = locale;
    state.labels = loadBuiltinLabels(locale);
    const html = renderActions([{ id: "run", title: "Run", estimatedDurationMinutes: minutes }], {}, { pageID: "page", sectionID: "commands" });
    assert.ok(html.replaceAll(/\u00a0|\u202f/g, " ").includes(`aria-label="${spoken}"`), html);
    assert.ok(html.includes(`<span>${visible}</span>`), html);
  }
});

test("#1974: Basic names goals, Advanced names tools, and Haplogroup Analysis has one primary button", async () => {
  const { renderActions } = await clientView();
  const table = parseTomlStrings(readFileSync(new URL("strings/strings.en.toml", wgsExtractRoot), "utf8"));
  const manifest = localizeManifest(await loadWgsExtractManifest(), table);
  const infoBam = manifest.pages.find(({ id }) => id === "info-bam");
  const ySection = infoBam.sections.find(({ id }) => id === "haplogroup-analysis");
  const mtSection = infoBam.sections.find(({ id }) => id === "haplogroup-analysis-mt");
  const admSection = infoBam.sections.find(({ id }) => id === "admixture-calculator");
  const microarray = manifest.pages.find(({ id }) => id === "dna-test-files").sections.find(({ id }) => id === "microarray-formats");
  for (const [mode, admixture, y, mt, dnaFiles] of [
    ["basic", "Find your Ancestral Roots", "Find Y haplogroup", "Find mtDNA haplogroup", "Generate"],
    ["advanced", "Run Ancestral Roots", "Run Yleaf", "Run Mito Haplogrep", "Generate"],
  ]) {
    const yHtml = renderActions(visibleActions(ySection.actions, mode), {}, { pageID: "info-bam", sectionID: ySection.id });
    const mtHtml = renderActions(visibleActions(mtSection.actions, mode), {}, { pageID: "info-bam", sectionID: mtSection.id });
    const admHtml = renderActions(visibleActions(admSection.actions, mode), {}, { pageID: "info-bam", sectionID: admSection.id });
    const formats = renderActions(visibleActions(microarray.actions, mode), {}, { pageID: "dna-test-files", sectionID: microarray.id });
    assert.match(admHtml, /class="action-button ready[^"]*" data-action-id="run-admixture"/);
    assert.match(yHtml, /class="action-button ready[^"]*" data-action-id="run-yleaf"/);
    assert.match(mtHtml, /class="action-button ready[^"]*" data-action-id="run-haplogrep"/);
    assert.ok(admHtml.includes(`<span>${admixture}</span>`));
    assert.ok(yHtml.includes(`<span>${y}</span>`));
    assert.ok(mtHtml.includes(`<span>${mt}</span>`));
    assert.ok(formats.includes(`<span>${dnaFiles}</span>`));
  }
});

test("#1984 DNA-test files shows only the chosen input and keeps the output override in Advanced", async () => {
  const { state, renderSection } = await clientView();
  state.manifest = await loadWgsExtractManifest();
  const page = state.manifest.pages.find(({ id }) => id === "dna-test-files");
  const inputs = page.sections.find(({ id }) => id === "inputs");

  state.uiMode = "basic";
  state.fieldValues = { microarray_input_source: "bam_path", bam_path: "/data/sample.bam", vcf_path: "/data/sample.vcf" };
  const bamInputs = renderSection(inputs, page);
  assert.match(bamInputs, /value="\/data\/sample\.bam"/);
  assert.doesNotMatch(bamInputs, /data-field-id="(?:vcf_path|out_dir)"/);

  state.fieldValues.microarray_input_source = "vcf_path";
  const vcfInputs = renderSection(inputs, page);
  assert.match(vcfInputs, /value="\/data\/sample\.vcf"/);
  assert.doesNotMatch(vcfInputs, /data-field-id="(?:bam_path|out_dir)"/);

  state.uiMode = "advanced";
  assert.doesNotMatch(renderSection(inputs, page), /data-field-id="out_dir"/);
  const refinements = page.sections.find(({ id }) => id === "microarray-refinements");
  assert.match(renderSection(refinements, page), /data-field-id="microarray_sample"/);
  state.fieldValues.microarray_input_source = "bam_path";
  assert.doesNotMatch(renderSection(refinements, page), /data-field-id="microarray_sample"/);
});

test("#1974: the Example Datasets download button follows the requested download", async () => {
  const { renderActions } = await clientView();
  const manifest = await loadWgsExtractManifest();
  const section = manifest.pages.find(({ id }) => id === "datasets").sections.find(({ id }) => id === "example-datasets");
  const actions = visibleActions(section.actions, "advanced");
  for (const [tag, all, expected] of [
    ["", false, "example-download-starter"],
    ["cram", false, "example-download-large-tag"],
    ["cram", true, "example-download-all"],
  ]) {
    const html = renderActions(actions, {
      fieldValues: { example_tag: tag },
      checkedOptions: { example_all: all ? "--all" : "" },
    }, { pageID: "datasets", sectionID: section.id });
    const download = [...html.matchAll(/class="action-button ready[^"]*" data-action-id="(example-download[^"]*)"/g)];
    assert.deepEqual(download.map(([, id]) => id), [expected]);
  }
});

test("4-state action buttons reflect already-run and contig-unavailable status", async () => {
  const { state, renderActions } = await clientView();
  const manifest = await loadWgsExtractManifest();
  state.manifest = manifest;
  const prevRoot = state.bundleRootPath;
  state.bundleRootPath = "/tmp/bundle";
  try {
  const origins = manifest.pages.find(({ id }) => id === "origins");
  const admixSection = origins.sections.find((s) => s.actions?.some(({ id }) => id === "run-admixture"));
  const admixAction = admixSection.actions.find(({ id }) => id === "run-admixture");
  const ctx = {
    fieldValues: { admixture_input_source: "bam_path", bam_path: "/data/sample.bam" },
    checkedOptions: {},
    bundleRootPath: "/tmp/bundle",
  };
  const owner = { pageID: "origins", sectionID: admixSection.id };
  const ctxKey = JSON.stringify({
    fieldValues: ctx.fieldValues,
    checkedOptions: {},
    configValues: undefined,
    rowValues: undefined,
    bundleRootPath: "/tmp/bundle",
  });
  const cacheKey = `${ctxKey}::origins/${admixSection.id}/run-admixture`;

  // Already run: green class + checkmark badge, wait estimate suppressed
  state.actionStatuses.set(cacheKey, { alreadyRun: true });
  const doneHtml = renderActions([admixAction], ctx, owner);
  assert.match(doneHtml, /class="action-button already-run[^"]*" data-action-id="run-admixture"/);
  assert.match(doneHtml, /class="action-done-badge"/);
  assert.doesNotMatch(doneHtml, /class="action-estimate"/);

  // Unavailable due to missing contigs: disabled + tooltip reason
  state.actionStatuses.set(cacheKey, { unavailableReason: "Selected file does not contain autosomal chromosomes (chr1–chr22)." });
  const unavailHtml = renderActions([admixAction], ctx, owner);
  assert.match(unavailHtml, /data-action-id="run-admixture"[\s\S]*disabled>/);
  assert.match(unavailHtml, /autosomal chromosomes/);
  state.actionStatuses.delete(cacheKey);
  } finally {
    state.bundleRootPath = prevRoot;
  }
});

test("a rows checkbox group without a group name does not indent its options", async () => {
  // UI audit: Extract's Formats checkboxes sat behind an empty name column, out of line with the other fields.
  const { renderCheckboxGroup } = await clientView();
  const html = renderCheckboxGroup({
    id: "formats", kind: "checkboxGroup", label: "Formats", layout: "rows",
    options: [{ id: "bam", title: "BAM" }, { id: "v5", title: "v5", group: "23andMe" }],
  });

  assert.equal(html.match(/class="option-row untitled"/g)?.length, 1);
  assert.equal(html.match(/class="option-row-title"/g)?.length, 1);
  assert.match(html, /class="option-row-title">23andMe</);
});

test("the command output toggle never floats over the output", async () => {
  // UI audit: the show/hide button sat on top of the last lines of output and the result summary.
  const { state, renderTerminalPane } = await clientView();
  const headerToggle = /<header class="terminal-header">[\s\S]*data-terminal-toggle[\s\S]*<\/header>/;
  state.isTerminalVisible = true;
  assert.match(renderTerminalPane(), headerToggle);

  state.isTerminalVisible = false;
  assert.match(renderTerminalPane(), headerToggle);
});

test("collapsing the Jobs pane keeps its row of job tabs and flips the arrow", async () => {
  const { state, renderTerminalPane, appendTerminal } = await clientView();
  appendTerminal("command", "Sort BAM");

  state.isTerminalVisible = true;
  let html = renderTerminalPane();
  assert.match(html, /data-terminal-tab="1"[\s\S]*Sort BAM/);
  assert.match(html, /class="terminal-log"/);
  assert.match(html, /aria-expanded="true"[^>]*>[\s\S]*⌄/);

  state.isTerminalVisible = false;
  html = renderTerminalPane();
  assert.match(html, /class="terminal-panel collapsed"/);
  assert.match(html, /data-terminal-tab="1"[\s\S]*Sort BAM/);
  assert.doesNotMatch(html, /class="terminal-log"/);
  assert.match(html, /aria-expanded="false"[^>]*>[\s\S]*⌃/);
});

test("job tabs keep the newest next to the pane buttons, and a job opened from the list moves there", async () => {
  // User request: as tabs pile up, the oldest drop off the left so Copy and Hide stay in view.
  const { state, renderTerminalPane, appendTerminal, openJob } = await clientView();
  const first = appendTerminal("command", "First");
  appendTerminal("command", "Second");
  appendTerminal("command", "Third");
  const strip = () => renderTerminalPane().match(/<div class="terminal-job-tabs">([\s\S]*?)<\/div>/)[1];
  const titles = () => [...strip().matchAll(/<span>([^<]+)<\/span>/g)].map(([, title]) => title);

  assert.match(renderTerminalPane(), /<div class="terminal-tabs">\s*<span class="terminal-tab-wrap[^"]*main/);
  assert.deepEqual(titles(), ["Third", "Second", "First"]);

  openJob(first);
  assert.deepEqual(titles(), ["First", "Third", "Second"]);
  assert.equal(state.terminalEntries[state.activeTerminalIndex].title, "First");
});

test("while the Jobs list shows, the tab row holds only Jobs; collapsed or on another tab it shows the job tabs", async () => {
  // User request: the Jobs list's rows repeat the job tabs, so showing both looked duplicated.
  const { state, renderTerminalPane, appendTerminal } = await clientView();
  appendTerminal("command", "First");
  appendTerminal("command", "Second");
  const titles = () => [...renderTerminalPane().match(/<div class="terminal-job-tabs">([\s\S]*?)<\/div>/)[1].matchAll(/<span>([^<]+)<\/span>/g)].map(([, title]) => title);

  state.activeTerminalIndex = 0;
  state.isTerminalVisible = true;
  assert.deepEqual(titles(), []);
  assert.match(renderTerminalPane(), /<div class="terminal-tabs">\s*<span class="terminal-tab-wrap active main/);
  assert.match(renderTerminalPane(), /class="jobs-table"[\s\S]*First/);

  state.isTerminalVisible = false;
  assert.deepEqual(titles(), ["Second", "First"]);

  state.isTerminalVisible = true;
  state.activeTerminalIndex = 1;
  assert.deepEqual(titles(), ["Second", "First"]);
});

test("an action without a disk estimate shows no empty precheck banner", async () => {
  // UI audit: Extract's Realign showed a blank blue box when the server had no disk estimate for the chosen BAM.
  const { state, renderActions } = await clientView();
  const { actionPrecheckKey, contextWithFileState } = await import("../dist/web/src/client/operations.js");
  const action = { id: "realign", title: "Realign", precheck: { diskSpaceGB: "10" }, command: { executable: "tool" } };
  const context = { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} };
  const owner = { pageID: "extract", sectionID: "realign" };
  const key = actionPrecheckKey(action, contextWithFileState(context), { ...owner, actionID: action.id });
  const render = () => renderActions([action], context, owner);

  state.actionPrechecks.set(key, {});
  assert.doesNotMatch(render(), /precheck-banner/);

  state.actionPrechecks.set(key, { severity: "info", title: "Disk space estimate", message: "Estimated 10 GB needed." });
  assert.match(render(), /class="action-stack has-precheck"[\s\S]*class="precheck-banner info"[\s\S]*Estimated 10 GB needed\./);
});

test("descriptive text widths follow the window, not a fixed pixel cap", () => {
  // Owner report: explanatory text stayed a fixed width when the window was widened.
  const css = readFileSync(new URL("../web/styles.css", import.meta.url), "utf8");
  const rules = css.replace(/@media[^{]*\{/g, "");
  assert.deepEqual(rules.match(/max-(?:width|inline-size):\s*\d+px/g) ?? [], []);
});

test("a path field shows its full path on hover", async () => {
  // Polish pass: a long BAM path was cut off in its field with no way to read it.
  const { state, renderTextControl } = await clientView();
  const path = "/data/samples/run-2026/very/long/folder/HG00096.hg19-mini_aligned.bam";
  state.fieldValues = { bam_path: path };
  const html = renderTextControl({ id: "bam_path", kind: "path", label: "BAM/CRAM" });
  assert.match(html, new RegExp(`value="${path}" title="${path}"`));

  state.fieldValues = { bam_path: "" };
  assert.doesNotMatch(renderTextControl({ id: "bam_path", kind: "path", label: "BAM/CRAM" }), /title=/);
});

test("Reference Data Path shows the resolved folder without rewriting its workspace template", async () => {
  const { state, renderTextControl } = await clientView();
  const page = parseJsonWithComments(readFileSync(new URL("../../examples/WGSExtract/pages/library.json", import.meta.url), "utf8"));
  const control = page.sections.flatMap((section) => section.controls ?? []).find(({ id }) => id === "ref_path");
  state.bundleRootPath = "/application/bundle";
  state.usersWorkspacePath = "/volumes/large disk/wgs-extract";
  state.fieldValues = { ref_path: "{{usersWorkspace}}/reference" };
  assert.match(renderTextControl(control), /value="\/volumes\/large disk\/wgs-extract\/reference"/);
  assert.equal(state.fieldValues.ref_path, "{{usersWorkspace}}/reference");

  state.usersWorkspacePath = "D:\\large disk\\wgs-extract";
  assert.match(renderTextControl(control), /value="D:\\large disk\\wgs-extract\\reference"/);
  state.fieldValues.ref_path = "{{bundleWorkspace}}/reference";
  assert.match(renderTextControl(control), /value="\/application\/bundle\/reference"/);
  state.dataSourcePayloads.set("control:reference_data", { displayPaths: { ref_path: "/home/owner/reference" } });
  for (const configured of ["~/reference", "reference"]) {
    state.fieldValues.ref_path = configured;
    assert.match(renderTextControl(control), /value="\/home\/owner\/reference"/);
    assert.equal(state.fieldValues.ref_path, configured);
  }
  state.fieldValues.ref_path = "/custom/reference";
  assert.match(renderTextControl(control), /value="\/custom\/reference"/);
});

test("setup steps name their kind in words, never the manifest id", async () => {
  // Owner request: Settings showed internal step kinds such as "setupScript" and "pathTool".
  const { setupStepKinds } = await import("../dist/shared/setup-step-kinds.js");
  const { state, renderSetupStatusSection } = await clientView();
  for (const locale of ["en", "de"]) {
    state.labels = loadBuiltinLabels(locale);
    state.manifest = {
      id: "demo", pages: [],
      setup: { steps: [...setupStepKinds, "futureKind"].map((kind) => ({ id: kind, kind, label: kind, value: "x" })) },
    };
    const [appUpdater, ...kinds] = [...renderSetupStatusSection().matchAll(/class="setup-step-kind">([^<]*)</g)].map((match) => match[1]);
    assert.equal(appUpdater, state.labels.setupStepKindAppUpdateLabel, "the app's own update check comes first");
    assert.equal(kinds.length, setupStepKinds.length + 1);
    assert.equal(kinds.at(-1), "", "an unknown kind shows nothing");
    for (const [index, kind] of setupStepKinds.entries()) {
      assert.ok(kinds[index] && kinds[index] !== kind, `${locale}: ${kind} shows "${kinds[index]}"`);
    }
  }
});

test("setup's first step reports the app's own update check", async () => {
  // Owner request: rerunning setup also shows whether the app itself needs an update.
  const { state, renderSetupStatusSection } = await clientView();
  state.labels = {};
  state.manifest = { id: "demo", pages: [], setup: { steps: [{ id: "tool", kind: "pathTool", label: "Tool", value: "x" }] } };
  state.networkSettings = { consent: "accepted", allowUpdateChecks: true, mode: "full", detectedCost: "unknown" };
  const appRow = () => {
    const html = renderSetupStatusSection();
    const row = /<li class="setup-step (\w+)" data-setup-app-update>[\s\S]*?class="setup-step-label">([^<]*)</.exec(html);
    assert.ok(row, "the app update row renders");
    assert.ok(html.indexOf("data-setup-app-update") < html.indexOf(">Tool<"), "it is the first step");
    return [row[1], row[2]];
  };
  Object.assign(state.update, { supported: false, checked: false, status: "idle" });
  assert.deepEqual(appRow(), ["pending", "Unavailable"]);
  Object.assign(state.update, { supported: true, status: "checking" });
  assert.deepEqual(appRow(), ["running", "Running"]);
  Object.assign(state.update, { checked: true, status: "none" });
  assert.deepEqual(appRow(), ["ok", "OK"]);
  Object.assign(state.update, { status: "available" });
  assert.deepEqual(appRow(), ["warning", "Update available"]);
  Object.assign(state.update, { status: "error" });
  assert.deepEqual(appRow(), ["failed", "Failed"]);
  // A failed startup check is quiet in the sidebar, but Setup reports it.
  Object.assign(state.update, { checked: true, status: "idle" });
  assert.deepEqual(appRow(), ["failed", "Failed"]);
  // A found update stays reported after its download fails.
  Object.assign(state.update, { status: "error", availableVersion: "0.9.1" });
  assert.deepEqual(appRow(), ["warning", "Update available"]);
  Object.assign(state.update, { status: "none", availableVersion: "" });
  state.networkSettings.allowUpdateChecks = false;
  assert.deepEqual(appRow(), ["pending", "Off"]);
  Object.assign(state.networkSettings, { allowUpdateChecks: true, mode: "off" });
  assert.deepEqual(appRow(), ["pending", "Off"]);
});

test("Allowed Folders to Access ends with Allowed Network Access and Allow check for updates, greyed out and unchecked while Off", async () => {
  // Owner request: Allowed Network Access sits at the bottom of Allowed Folders to Access, with a separate update-check checkbox.
  const { state, renderAllowedFoldersSection, renderSetupStatusSection } = await clientView();
  state.labels = { networkMode: "Allowed Network Access" };
  state.manifest = { id: "demo", pages: [], setup: { steps: [{ id: "tool", kind: "pathTool", label: "Tool", value: "x" }] } };
  state.setupRun = { status: "ok", results: [] };
  state.setupExpanded = false;
  const checkbox = () => /<input type="checkbox" data-network-setting="allowUpdateChecks"[^>]*>/.exec(renderAllowedFoldersSection())?.[0] ?? "";
  state.networkSettings = { consent: "accepted", allowUpdateChecks: true, mode: "low", detectedCost: "unknown" };
  const html = renderAllowedFoldersSection();
  assert.match(html, /id="network-mode-picker"/, "visible in Allowed Folders to Access");
  assert.ok(html.indexOf("network-mode-picker") < html.indexOf("allowUpdateChecks"), "the checkbox is below Allowed Network Access");
  assert.doesNotMatch(renderSetupStatusSection(), /id="network-mode-picker"/, "moved out of Setup");
  assert.match(checkbox(), / checked/);
  assert.doesNotMatch(checkbox(), /disabled/);
  state.networkSettings.allowUpdateChecks = false;
  assert.doesNotMatch(checkbox(), / checked/);
  Object.assign(state.networkSettings, { allowUpdateChecks: true, mode: "off" });
  assert.doesNotMatch(checkbox(), / checked/);
  assert.match(checkbox(), /disabled/);
});

test("the app version turns red when out of date, and a development run always is", async () => {
  // Owner request: an out-of-date version shows in red; Dev mode is out of date by definition.
  const { state, renderBundleHeader } = await clientView();
  state.labels = { setupVersionLabel: "Version", appVersionDevLabel: "Dev" };
  state.manifest = { id: "demo", displayName: "Demo", pages: [] };
  const version = () => /<p class="app-version([^"]*)"[^>]*>([^<]*)</.exec(renderBundleHeader())?.slice(1, 3);
  Object.assign(state, { appVersion: "0.9.0", appVersionDev: false });
  Object.assign(state.update, { status: "none" });
  assert.deepEqual(version(), ["", "Version 0.9.0"]);
  state.update.status = "available";
  assert.deepEqual(version(), [" out-of-date", "Version 0.9.0"]);
  // A failed download or install, or checking again, keeps the version the check found.
  Object.assign(state.update, { status: "error", availableVersion: "0.9.1" });
  assert.deepEqual(version(), [" out-of-date", "Version 0.9.0"]);
  Object.assign(state.update, { status: "checking" });
  assert.deepEqual(version(), [" out-of-date", "Version 0.9.0"]);
  Object.assign(state.update, { status: "none", availableVersion: "" });
  Object.assign(state, { appVersionDev: true });
  state.update.status = "none";
  assert.deepEqual(version(), [" out-of-date", "Version 0.9.0 Dev"]);
});

test("Standard UI Options starts collapsed and opens with its toggle", async () => {
  // Owner request: Standard UI Options is collapsible, collapsed by default.
  const { state, renderStandardOptionsAccessory } = await clientView();
  state.labels = { standardOptionsSectionTitle: "Standard UI Options", networkMode: "Allowed Network Access" };
  const html = () => renderStandardOptionsAccessory();
  assert.match(html(), /data-section-toggle="settings\/standard-ui-options" aria-expanded="false"/);
  assert.doesNotMatch(html(), /data-locale-picker|data-icon-set-picker/);
  state.toggledSections.add("settings/standard-ui-options");
  assert.match(html(), /aria-expanded="true"/);
  assert.match(html(), /data-icon-set-picker/);
  assert.doesNotMatch(html(), /network-mode-picker/, "Allowed Network Access lives in Allowed Folders to Access");
});

test("a top page leads the sidebar, and the selection badge names the picked entry until cleared", async () => {
  // Owner request: My Genomes sits first, and the entry picked there shows above Basic / Advanced.
  const { state, renderNavigation, renderControls } = await clientView();
  const { renderSelectionBadge } = await import("../dist/web/src/client/view/selection-badge.js");
  const page = (id, sidebarPlacement) => ({ id, title: id, summary: "", sidebarPlacement, sections: [] });
  state.manifest = {
    id: "fixture", displayName: "Fixture", summary: "",
    pages: [page("work"), page("library", "top"), page("settings", "bottom")],
    selection: { field: "entry_name", page: "library", tooltip: "Selected: {{value}}", clearTitle: "Clear" },
  };
  const nav = renderNavigation();
  assert.ok(nav.indexOf('class="nav-top"') < nav.indexOf('class="nav-primary"'));
  assert.match(nav, /class="nav-top">[\s\S]*data-page-id="library"[\s\S]*class="nav-primary">[\s\S]*data-page-id="work"/);
  assert.doesNotMatch(nav.slice(nav.indexOf('class="nav-primary"')), /data-page-id="library"/);
  assert.equal(renderSelectionBadge(), "", "nothing picked, no badge");
  state.fieldValues.entry_name = "Joe Bloggs";
  const badge = renderSelectionBadge();
  assert.match(badge, /data-page-id="library" title="Selected: Joe Bloggs"/);
  assert.match(badge, /<span>Joe Bloggs<\/span>/);
  assert.match(badge, /data-selection-clear title="Clear"/);
  // A hidden control holds a value for actions to use but draws nothing.
  assert.equal(renderControls([{ id: "entry_id", label: "Entry", kind: "hidden" }], {}, { pageID: "library", sectionID: "s" }, new Map()), "");
});

test("a long library table scrolls under a header row that stays in view", async () => {
  // Owner request: Reference Genomes' column names scrolled away with its many rows.
  const { state, renderLibraryList } = await clientView();
  state.labels = { actionsColumnTitle: "Actions" };
  const html = renderLibraryList(
    { id: "genomes", kind: "libraryList", label: "Genomes", columns: [{ id: "name", title: "Name" }], rowTemplate: { id: "{{id}}" }, items: [{ id: "hs38" }] },
    { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} },
    { pageID: "genomes", sectionID: "list", controlID: "genomes" },
  );
  // The table is its own scroll area: keyboard-scrollable, named, and keyed so a re-render keeps its place.
  assert.match(html, /class="table-wrap" data-scroll-key="control:genomes" tabindex="0" role="region" aria-label="Genomes"><table>\s*<thead><tr>\s*<th aria-sort="none"><button type="button" class="column-sort" data-library-sort="control:genomes" data-library-sort-column="name"[^>]*>Name</);

  const css = readFileSync(new URL("../web/styles.css", import.meta.url), "utf8");
  assert.match(css, /\.table-wrap \{[^}]*max-height:[^}]*overflow: auto;/);
  assert.match(css, /\.table-wrap thead th \{[^}]*position: sticky;[^}]*top: 0;/);
});

test("a library row shows a column's detail under its value and a leading action before its first column", async () => {
  // Owner request: My Genomes lists an entry's file types under its sample ID, with Select left of the name.
  const { state, renderLibraryList } = await clientView();
  state.labels = { actionsColumnTitle: "Actions", libraryFilterLabel: "Filter" };
  const html = renderLibraryList({
    id: "entries", kind: "libraryList", label: "Entries",
    columns: [{ id: "name", title: "Name" }, { id: "sample_id", title: "Sample ID", detail: "file_types" }],
    rowTemplate: { id: "{{id}}", title: "{{id}}", values: { sample_id: "{{sample_id}}", file_types: "{{file_types}}" } },
    items: [{ id: "joe", sample_id: "AB12345", file_types: "BAM/CRAM · VCF" }],
    rowActions: [
      { id: "select", title: "Select", iconOnly: true, placement: "leading", setFields: { entry: "{{row.id}}" } },
      { id: "remove", title: "Remove", iconOnly: true, command: { executable: "tool", arguments: ["remove", "{{row.id}}"] } },
    ],
  }, { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} }, { pageID: "library", sectionID: "list", controlID: "entries" });
  const headings = [...html.matchAll(/<th[^>]*>([\s\S]*?)<\/th>/g)].map(([, inner]) => /Actions|Sample ID|Name/.exec(inner)?.[0]);
  assert.deepEqual(headings, ["Actions", "Name", "Sample ID", "Actions"]);
  const row = /<tr data-filter-text="([^"]*)"[^>]*>([\s\S]*?)<\/tr>/.exec(html);
  const cells = [...row[2].matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].map(([, inner]) => inner);
  assert.equal(cells.length, 4);
  assert.match(cells[0], /data-action-id="select"/);
  assert.doesNotMatch(cells[0], /data-action-id="remove"/);
  assert.match(cells[2], /AB12345<div class="cell-detail">BAM\/CRAM · VCF<\/div>/);
  assert.match(cells[3], /data-action-id="remove"/);
  // The keyword filter finds an entry by the file types it holds.
  assert.match(row[1], /vcf/);
});

test("a build cell shows its short label colored by major build, its full name on hover", async () => {
  // Owner request: My Genomes shows 37, 38, T1, T2 or T3 as Reference Data does, with the full name as a tooltip.
  const { renderRowCell } = await clientView();
  const column = { id: "build", title: "Build", valueTooltip: "build_name" };
  const cell = (build, name) => renderRowCell({ id: "a", values: { build, build_name: name } }, column);
  assert.match(cell("37", "GRCh37"), /class="pill build primary" tabindex="0" data-tooltip="GRCh37">37</);
  assert.match(cell("38", "GRCh38"), /class="pill build success"[^>]*>38</);
  for (const label of ["T1", "T2", "T3"]) {
    assert.match(cell(label, "T2T"), new RegExp(`class="pill build warning"[^>]*>${label}<`));
  }
  assert.doesNotMatch(renderRowCell({ id: "a", values: { build: "38" } }, column), /data-tooltip/);
});

test("a selectable library list checks rows into a field, and rows that leave the list leave it", async () => {
  // Owner request: My Genomes' entry files are checked, then removed or marked by the buttons below the list.
  const { state, renderLibraryList } = await clientView();
  const { keepListedSelection } = await import("../dist/web/src/client/operations-data.js");
  state.labels = { actionsColumnTitle: "Actions", libraryFilterLabel: "Filter", librarySelectAllLabel: "Check all the rows shown" };
  const control = {
    id: "files", kind: "libraryList", label: "Files",
    selectable: { field: "checked_files", value: "path" },
    columns: [{ id: "name", title: "Name" }],
    rowTemplate: { id: "{{path}}", title: "{{name}}", values: { path: "{{path}}" } },
    items: [{ name: "a.bam", path: "/lab/a.bam" }, { name: "b.vcf", path: "/lab/b.vcf" }],
  };
  state.manifest = { id: "demo", pages: [{ id: "library", title: "Library", sections: [{ id: "list", controls: [control] }] }] };
  const render = () => renderLibraryList(control, { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} }, { pageID: "library", sectionID: "list", controlID: "files" });
  const boxes = (html) => [...html.matchAll(/<input type="checkbox" data-library-select="checked_files"\s+value="([^"]*)" aria-label="([^"]*)"\s*(checked)?/g)]
    .map(([, value, label, checked]) => [value, label, Boolean(checked)]);
  const all = (html) => /<input type="checkbox" data-library-select-all="checked_files"[^>]*>/.exec(html)?.[0] ?? "";

  state.fieldValues.checked_files = "/lab/b.vcf";
  let html = render();
  // A box before each row's name, named for the row; the heading's box checks all the rows shown.
  assert.deepEqual(boxes(html), [["/lab/a.bam", "a.bam", false], ["/lab/b.vcf", "b.vcf", true]]);
  assert.match(all(html), /aria-label="Check all the rows shown"/);
  assert.doesNotMatch(all(html), / checked>/);
  state.fieldValues.checked_files = "/lab/a.bam\n/lab/b.vcf";
  assert.match(all(render()), / checked>/);

  // After a removal the list no longer has b.vcf, so it is no longer checked.
  keepListedSelection("control:files", { items: [{ name: "a.bam", path: "/lab/a.bam" }] });
  assert.equal(state.fieldValues.checked_files, "/lab/a.bam");
});

test("a selectable list leaves out the rows its removed field lists, until its data source stops returning them", async () => {
  // Owner request: Remove from Proposed takes My Genomes proposals off the list and leaves their files as they are.
  const { state, renderLibraryList } = await clientView();
  const { keepListedSelection } = await import("../dist/web/src/client/operations-data.js");
  state.labels = { actionsColumnTitle: "Actions", libraryFilterLabel: "Filter", librarySelectAllLabel: "Check all" };
  const control = {
    id: "proposals", kind: "libraryList", label: "Proposed",
    selectable: { field: "checked", value: "key", removedField: "removed" },
    columns: [{ id: "name", title: "Name" }],
    rowTemplate: { id: "{{key}}", title: "{{key}}", values: { key: "{{key}}" } },
    items: [{ key: "ann" }, { key: "bob" }, { key: "cy" }],
  };
  state.manifest = { id: "demo", pages: [{ id: "library", title: "Library", sections: [{ id: "list", controls: [control] }] }] };
  const shown = () => [...renderLibraryList(control, { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} }, { pageID: "library", sectionID: "list", controlID: "proposals" })
    .matchAll(/data-library-select="checked"\s+value="([^"]*)"/g)].map(([, value]) => value);

  state.fieldValues = { checked: "bob\ncy", removed: "ann" };
  assert.deepEqual(shown(), ["bob", "cy"]);
  // A reload that still returns ann keeps it removed, and never leaves it checked.
  state.fieldValues = { checked: "ann\nbob", removed: "ann" };
  keepListedSelection("control:proposals", { items: [{ key: "ann" }, { key: "bob" }] });
  assert.deepEqual([state.fieldValues.checked, state.fieldValues.removed], ["bob", "ann"]);
  // A scan that no longer finds it (another folder) forgets the removal.
  keepListedSelection("control:proposals", { items: [{ key: "bob" }] });
  assert.equal(state.fieldValues.removed, "");
});

test("library table headings sort ascending, then descending, and Default Sort restores the original order", async () => {
  // Owner request: sortable column headings on Reference Data, Reference Genomes and Tools, and a Default Sort button.
  const { state, renderLibraryList } = await clientView();
  const { nextLibrarySort } = await import("../dist/web/src/client/view/library-sort.js");
  state.labels = { actionsColumnTitle: "Actions", librarySortDefaultTitle: "Default Sort", libraryFilterLabel: "Filter" };
  const control = {
    id: "genomes", kind: "libraryList", label: "Genomes",
    columns: [{ id: "name", title: "Name" }, { id: "size", title: "Size" }],
    rowTemplate: { id: "{{id}}", title: "{{id}}", values: { size: "{{size}}" } },
    items: [{ id: "hs38", size: "3.1 GB" }, { id: "T2T v10", size: "" }, { id: "hg19", size: "900 MB" }, { id: "T2T v9", size: "12 GB" }],
  };
  const render = () => renderLibraryList(control, { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} }, { pageID: "genomes", sectionID: "list", controlID: "genomes" });
  // A cell's text: the text runs between its tags, read out rather than stripping tags from the markup.
  const cellText = (html) => [...html.matchAll(/(?:^|>)([^<]*)/g)].map(([, text]) => text).join("").trim();
  const cells = (index) => [...render().matchAll(/<tr data-filter-text=[^>]*>([\s\S]*?)<\/tr>/g)]
    .map((row) => cellText([...row[1].matchAll(/<td>([\s\S]*?)<\/td>/g)][index]?.[1] ?? ""));
  const sort = (column) => state.librarySorts.set("control:genomes", nextLibrarySort(state.librarySorts.get("control:genomes"), column));
  const resetButton = () => /<button[^>]*data-library-sort-reset="control:genomes"[^>]*>/.exec(render())?.[0] ?? "";
  const original = cells(0);
  assert.deepEqual(original, ["hs38", "T2T v10", "hg19", "T2T v9"]);
  assert.match(resetButton(), /disabled/, "nothing to reset before a column is chosen");

  sort("size");
  assert.deepEqual(cells(1), ["900 MB", "3.1 GB", "12 GB", ""], "sizes compare by bytes, ascending first; an empty cell stays last");
  assert.match(render(), /<th aria-sort="ascending"><button[^>]*data-library-sort-column="size"[^>]*>Size<span class="column-sort-arrow" aria-hidden="true">▲</);
  assert.doesNotMatch(resetButton(), /disabled/);

  sort("size");
  assert.deepEqual(cells(1), ["12 GB", "3.1 GB", "900 MB", ""], "a second click reverses; an empty cell still stays last");
  assert.match(render(), /<th aria-sort="descending"><button[^>]*data-library-sort-column="size"[^>]*>Size<span class="column-sort-arrow" aria-hidden="true">▼</);

  sort("name");
  assert.deepEqual(cells(0), ["hg19", "hs38", "T2T v9", "T2T v10"], "another column starts ascending, in natural order");

  state.librarySorts.delete("control:genomes");
  assert.deepEqual(cells(0), original, "Default Sort restores the data source's order");
  assert.match(resetButton(), /disabled/);
});

test("Size sorting reads Reference Data's estimated, annotated and range sizes", async () => {
  // Review of #1701: Reference Data shows sizes such as "~40 KB", "~25 MB (built)", "~85 GB / build" and "~12–20 GB".
  const { sizeInBytes, sortedRows } = await import("../dist/web/src/client/view/library-sort.js");
  assert.equal(sizeInBytes("~40 KB"), 40e3);
  assert.equal(sizeInBytes("~25 MB (built)"), 25e6);
  assert.equal(sizeInBytes("~85 GB / build"), 85e9);
  assert.equal(sizeInBytes("~12–20 GB"), 12e9, "a range sorts by its low end");
  assert.equal(sizeInBytes("1.4 GB"), 1.4e9);
  assert.equal(sizeInBytes("v2.1.1"), undefined);
  const sizes = ["~1.5 GB", "~40 KB", "~12–20 GB", "~25 MB (built)", "1.4 GB", "~85 GB / build", "~2 MB", "~10 GB (v2.1.1)"];
  const rows = sizes.map((size, index) => ({ id: String(index), title: String(index), values: { size } }));
  const sorted = sortedRows(rows, [{ id: "size", title: "Size" }], { column: "size", descending: false }).map((row) => row.values.size);
  assert.deepEqual(sorted, ["~40 KB", "~2 MB", "~25 MB (built)", "1.4 GB", "~1.5 GB", "~10 GB (v2.1.1)", "~12–20 GB", "~85 GB / build"]);
});

test("re-rendering keeps a scrolled table where it was", async () => {
  // Review of #704: every render rebuilt the Reference Genomes table and scrolled it back to the top.
  const { captureKeyedScrollStates, restoreKeyedScrollStates } = await import("../dist/web/src/client/scroll-state.js");
  const table = (key, top = 0) => ({ dataset: { scrollKey: key }, scrollLeft: 0, scrollTop: top });
  const root = (elements) => ({ querySelectorAll: (selector) => (selector === "[data-scroll-key]" ? elements : []) });

  const before = root([table("control:genomes", 640), table("control:datasets", 80)]);
  const snapshots = captureKeyedScrollStates(before);
  const genomes = table("control:genomes");
  const other = table("control:other");
  restoreKeyedScrollStates(root([other, genomes]), snapshots);

  assert.equal(genomes.scrollTop, 640);
  assert.equal(other.scrollTop, 0, "a table that wasn't there before starts at the top");
});

test("a checkbox matrix shows each tool's row, offers only its types, and greys out a tool that isn't installed", async () => {
  const { state, renderSection } = await clientView();
  const matrix = {
    id: "callers", kind: "checkboxMatrix", label: "Callers", rowHeader: "Tool",
    unavailableTooltip: "%{tool} can't run here. %{note}", installTooltip: "%{tool} isn't installed.",
    columns: [{ id: "snp", title: "SNP" }, { id: "sv", title: "SV", advancedOnly: true }],
    matrixRows: ["types_fast", "types_sv"],
    dataSource: { path: "deps.sh" },
  };
  const fast = { id: "types_fast", kind: "checkboxGroup", label: "Fast", tools: ["fast"], action: "run-fast", options: [{ id: "snp", title: "SNP", selected: true }] };
  const sv = { id: "types_sv", kind: "checkboxGroup", label: "SVer", tools: ["sver"], action: "run-sv", advancedOnly: true,
    options: [{ id: "sv", title: "SV", fixed: true, selected: true, disabledTooltip: "Always SVs." }] };
  const run = (id) => ({ id, title: id, command: { executable: "tool", arguments: [id] } });
  const section = { id: "calling", title: "Calling", collapsible: false, controls: [matrix, fast, sv], actions: [run("run-fast"), run("run-sv"), run("other")] };
  const page = { id: "page", title: "Page", sections: [section] };
  state.manifest = { id: "demo", pages: [page] };
  state.uiMode = "advanced";
  state.dataSourcePayloads.set("control:callers", { tools: {
    fast: { status: "installed", canInstall: false, note: "" },
    sver: { status: "unavailable", canInstall: false, note: "Linux only." },
  } });
  const html = renderSection(section, page);
  const rows = html.match(/<tr[\s\S]*?<\/tr>/g).slice(1);
  assert.equal(rows.length, 2);
  // Each row runs its own action; the section doesn't repeat those below the matrix.
  assert.match(rows[0], /data-action-id="run-fast"/);
  assert.equal(html.match(/data-action-id="run-fast"/g).length, 1);
  assert.match(html, /data-action-id="other"/);
  // The installed tool's types are choices; it has no SV cell.
  assert.match(rows[0], /data-check-group="types_fast" value="snp"[^>]* checked/);
  assert.equal(rows[0].match(/type="checkbox"/g).length, 1);
  // The tool that can't run here is greyed out: its button is disabled and says why.
  assert.match(rows[1], /class="disabled"/);
  assert.match(rows[1], /SVer can('|&#39;)t run here\. Linux only\./);
  assert.match(rows[1], /<button[^>]*data-action-id="run-sv"[\s\S]*?disabled>/);
  // Basic mode leaves out the Advanced row and column.
  state.uiMode = "basic";
  const basic = renderSection(section, page);
  assert.doesNotMatch(basic, /run-sv|>SV</);
  assert.match(basic, /data-action-id="run-fast"/);
  // (AI): a caller the CLI can also run in Docker stays usable while its host tool is merely missing,
  // and is greyed out only when it can't run on this computer at all.
  state.uiMode = "advanced";
  fast.containerFallback = true;
  const fallback = (status) => {
    state.dataSourcePayloads.set("control:callers", { tools: {
      fast: { status, canInstall: true, note: "" },
      sver: { status: "unavailable", canInstall: false, note: "Linux only." },
    } });
    return renderSection(section, page).match(/<tr[\s\S]*?<\/tr>/g)[1];
  };
  assert.doesNotMatch(fallback("missing"), /class="disabled"/);
  assert.match(fallback("unavailable"), /class="disabled"/);
});

test("a checkbox group's Select all, Deselect all and Recommended buttons check every shown option, none, or the defaults", async () => {
  const { renderActions } = await clientView();
  const { bulkSelection } = await import("../dist/shared/rendering.js");
  const control = {
    id: "formats", kind: "checkboxGroup", label: "Formats",
    options: [{ id: "v5", title: "v5", selected: true }, { id: "v3", title: "v3" }, { id: "aadr", title: "AADR", advancedOnly: true }],
  };
  const select = (kind) => ({ id: kind, title: kind, checkSelection: { control: "formats", kind } });
  const html = renderActions(
    [{ id: "generate", title: "Generate", command: { executable: "tool" } }, select("all"), select("none"), select("recommended")],
    {}, { pageID: "page", sectionID: "formats" },
  );
  // The buttons share the Generate button's line.
  const stacks = html.split('class="action-stack').slice(1);
  assert.equal(stacks.length, 1);
  const line = stacks[0].slice(stacks[0].indexOf('class="action-button-line"'));
  assert.match(line, /data-action-id="generate"[\s\S]*data-bulk="all"/);
  assert.deepEqual([...line.matchAll(/data-bulk="(\w+)"/g)].map((match) => match[1]), ["all", "none", "recommended"]);
  assert.deepEqual([...bulkSelection(control, "all", [], "advanced")].sort(), ["aadr", "v3", "v5"]);
  // Basic mode's buttons leave alone the choices it hides.
  assert.deepEqual([...bulkSelection(control, "all", ["aadr"], "basic")].sort(), ["aadr", "v3", "v5"]);
  assert.deepEqual([...bulkSelection(control, "none", ["v3", "aadr"], "basic")], ["aadr"]);
  assert.deepEqual([...bulkSelection(control, "recommended", ["v3", "aadr"], "advanced")], ["v5"]);
});

test("checkbox options marked with a footnote get its number, and the group lists the notes it uses", async () => {
  const { renderCheckboxGroup } = await clientView();
  const html = renderCheckboxGroup({
    id: "formats", kind: "checkboxGroup", label: "Formats",
    footnotes: [{ id: "build36", text: "In Build 36." }, { id: "build38", text: "In Build 38." }],
    options: [{ id: "a", title: "A" }, { id: "b", title: "B", footnote: "build38" }],
  });
  // Build 38 keeps its number 2 though Build 36 isn't used here.
  assert.match(html, /B<sup class="footnote-ref"[^>]*>2<\/sup>/);
  assert.match(html, /<ol class="footnotes"><li[^>]*><sup[^>]*>2<\/sup> In Build 38\.<\/li><\/ol>/);
  assert.doesNotMatch(html, /In Build 36/);
});

test("Variant Calling places Select All and Deselect All inline beside Merged and Realign hoists its disk estimate above one button row", async () => {
  const { state, renderSection, renderActionRows } = await clientView();
  const { actionPrecheckKey, contextWithFileState } = await import("../dist/web/src/client/operations.js");
  const matrix = {
    id: "callers", kind: "checkboxMatrix", label: "Callers", rowHeader: "Tool",
    columns: [{ id: "snp", title: "SNP" }], matrixRows: ["types_fast"],
  };
  const fast = { id: "types_fast", kind: "checkboxGroup", label: "Fast", action: "run-fast", options: [{ id: "snp", title: "SNP", selected: true }] };
  const merge = { id: "vcf_merge", kind: "checkboxGroup", label: "Merged", layout: "inline", options: [{ id: "--merge", title: "Merged" }] };
  const section = {
    id: "calling", title: "Calling", collapsible: false,
    controls: [matrix, fast, merge],
    actions: [
      { id: "run-fast", title: "Fast", command: { executable: "tool" } },
      { id: "sel-all", title: "Select All", advancedOnly: true, checkSelection: { control: "callers", kind: "all" } },
      { id: "sel-none", title: "Deselect All", advancedOnly: true, checkSelection: { control: "callers", kind: "none" } },
    ],
  };
  const page = { id: "extract", title: "Extract", sections: [section] };
  state.manifest = { id: "demo", pages: [page] };
  state.uiMode = "advanced";
  const advHtml = renderSection(section, page);
  assert.match(advHtml, /class="control-row"[\s\S]*Merged[\s\S]*class="control-row-actions"[\s\S]*data-check-bulk="callers" data-bulk="all"[\s\S]*data-bulk="none"/);
  state.uiMode = "basic";
  assert.doesNotMatch(renderSection(section, page), /data-check-bulk="callers"/);

  const realign = { id: "realign", title: "Realign", precheck: { diskSpaceGB: "10" }, command: { executable: "tool" } };
  const unalign = { id: "unalign", title: "Unalign", command: { executable: "tool" } };
  const context = { fieldValues: {}, checkedOptions: {}, configValues: {}, rowValues: {} };
  const owner = { pageID: "extract", sectionID: "realign-commands" };
  const key = actionPrecheckKey(realign, contextWithFileState(context), { ...owner, actionID: realign.id });
  state.actionPrechecks.set(key, { severity: "info", title: "Disk space estimate", message: "Estimated 10 GB needed." });
  const rowHtml = renderActionRows([realign, unalign], context, owner, new Map());
  assert.match(rowHtml, /class="action-row"><div class="action-row-prechecks">[\s\S]*Estimated 10 GB needed\.[\s\S]*<\/div>\s*<span class="action-stack"[\s\S]*data-action-id="realign"[\s\S]*data-action-id="unalign"/);
});

test("checkboxMatrix serializes overlapping bulk updates and keeps installed fixed cells clickable", async () => {
  const { state, renderSection } = await clientView();
  const { checkedOptionGroupsChanged } = await import("../dist/web/src/client/operations.js");
  const { readFileSync } = await import("node:fs");
  const matrix = {
    id: "callers", kind: "checkboxMatrix", label: "Callers", rowHeader: "Tool",
    installTooltip: "%{tool} isn't installed.",
    columns: [{ id: "snp", title: "SNP" }, { id: "indel", title: "Indel" }],
    matrixRows: ["types_fixed", "types_missing"],
    dataSource: { path: "deps.sh" },
  };
  const fixedRow = {
    id: "types_fixed", kind: "checkboxGroup", label: "FixedCaller", tools: ["fixed"], action: "run-fixed",
    options: [{ id: "snp", title: "SNP", fixed: true, selected: true }, { id: "indel", title: "Indel", fixed: true, selected: true }],
  };
  const missingRow = {
    id: "types_missing", kind: "checkboxGroup", label: "MissingCaller", tools: ["missing"], action: "run-missing",
    options: [{ id: "snp", title: "SNP", fixed: true, selected: true }],
  };
  const run = (id, rowID) => ({
    id, title: id, command: { executable: "tool", arguments: [id] },
    disabledWhen: [{ placeholder: rowID, exists: false }],
  });
  const section = { id: "calling", title: "Calling", collapsible: false, controls: [matrix, fixedRow, missingRow], actions: [run("run-fixed", "types_fixed"), run("run-missing", "types_missing")] };
  const page = { id: "page", title: "Page", sections: [section] };
  state.manifest = { id: "demo", pages: [page] };
  state.uiMode = "advanced";
  state.dataSourcePayloads.set("control:callers", { tools: {
    fixed: { status: "installed", canInstall: false, note: "" },
    missing: { status: "missing", canInstall: true, note: "" },
  } });

  // Installed fixed cells stay clickable (with data-check-fixed="true") while unavailable ones stay disabled.
  state.checkedOptions = { types_fixed: new Set(), types_missing: new Set() };
  const html = renderSection(section, page);
  const rows = html.match(/<tr[\s\S]*?<\/tr>/g).slice(1);
  assert.match(rows[0], /data-check-group="types_fixed" value="snp" data-check-fixed="true"[^>]*>(?!.*disabled)/);
  assert.doesNotMatch(rows[0], /data-check-group="types_fixed"[^>]*disabled/);
  assert.match(rows[0], /<button[^>]*data-action-id="run-fixed"[\s\S]*?disabled>/);
  assert.match(rows[1], /data-check-group="types_missing"[^>]*disabled/);

  // Overlapping bulk updates (Select All immediately followed by Deselect All) persist strictly in click order.
  const originalFetch = globalThis.fetch;
  const savedBodies = [];
  let markFirstStarted;
  let releaseFirst;
  const firstStarted = new Promise((resolve) => { markFirstStarted = resolve; });
  const firstHold = new Promise((resolve) => { releaseFirst = resolve; });
  globalThis.fetch = async (_url, init) => {
    const body = JSON.parse(init.body);
    savedBodies.push(body.state.checkedOptions);
    if (savedBodies.length === 1) {
      markFirstStarted();
      await firstHold;
    }
    return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
  };
  try {
    const first = checkedOptionGroupsChanged([
      { control: fixedRow, selectedIDs: new Set(["snp", "indel"]) },
      { control: missingRow, selectedIDs: new Set(["snp"]) },
    ]);
    await firstStarted;
    const second = checkedOptionGroupsChanged([
      { control: fixedRow, selectedIDs: new Set() },
      { control: missingRow, selectedIDs: new Set() },
    ]);
    await Promise.resolve();
    assert.equal(savedBodies.length, 1);
    releaseFirst();
    await Promise.all([first, second]);
  } finally {
    globalThis.fetch = originalFetch;
  }
  assert.equal(savedBodies.length, 2);
  assert.deepEqual(savedBodies[0].types_fixed, ["indel", "snp"]);
  assert.deepEqual(savedBodies[0].types_missing, ["snp"]);
  assert.deepEqual(savedBodies[1].types_fixed, []);
  assert.deepEqual(savedBodies[1].types_missing, []);

  // WGSExtract extract.json leaves GATK and DeepVariant without containerFallback and gates all callers via disabledWhen.
  const extractPage = JSON.parse(readFileSync(new URL("../../examples/WGSExtract/pages/extract.json", import.meta.url), "utf8"));
  const vc = extractPage.sections.find((entry) => entry.id === "variant-calling");
  const byControl = new Map(vc.controls.map((c) => [c.id, c]));
  assert.equal(byControl.get("vcf_types_gatk").containerFallback, undefined);
  assert.equal(byControl.get("vcf_types_deepvariant").containerFallback, undefined);
  const callerActions = vc.actions.filter((a) => !a.checkSelection);
  assert.ok(callerActions.length >= 8);
  for (const action of callerActions) {
    assert.ok(Array.isArray(action.disabledWhen) && action.disabledWhen.length > 0, `${action.id} should declare disabledWhen`);
  }
});

test("library list row actions keep disabled notes in tooltips instead of duplicating them under Actions buttons", async () => {
  const { state, renderLibraryList } = await clientView();
  state.labels.libraryTagLabels = { mandatory: "Mandatory", "pre-installed": "Pre-Installed", optional: "Optional" };
  state.labels.libraryStatusLabels = { installed: "Installed", missing: "Missing", unavailable: "Not Available" };
  const control = {
    id: "tools", kind: "libraryList", label: "Tools",
    columns: [{ id: "name", title: "Tool" }, { id: "details", title: "Version or note" }],
    rows: [
      { id: "java", title: "java", status: "installed", tags: [{ id: "pre-installed", title: "pre-installed" }], values: { name: "java", details: "openjdk 21", action: "" } },
      { id: "bonefish", title: "bonefish", status: "missing", tags: [{ id: "optional", title: "optional" }], values: { name: "bonefish", details: "Install bonefish manually.", note: "Install bonefish manually.", action: "manual" } },
      { id: "sambamba", title: "sambamba", status: "unavailable", tags: [{ id: "optional", title: "optional" }], values: { name: "sambamba", details: "Linux only.", note: "Linux only.", action: "unavailable" } },
    ],
    rowActions: [
      { id: "tool-manual", title: "Install it yourself", tooltip: "Install it yourself.", disabledTooltip: "{{row.note}}", visibleWhen: [{ placeholder: "row.action", equals: "manual" }], disabledWhen: [{ placeholder: "row.action", equals: "manual" }] },
      { id: "tool-unavailable", title: "Not available", tooltip: "Not available here.", disabledTooltip: "{{row.note}}", visibleWhen: [{ placeholder: "row.action", equals: "unavailable" }], disabledWhen: [{ placeholder: "row.action", equals: "unavailable" }] },
    ],
  };
  const html = renderLibraryList(control, {}, { pageID: "tools", sectionID: "tool-management" });
  assert.match(html, />Pre-Installed</);
  assert.match(html, />Not Available</);
  assert.doesNotMatch(html, /class="action-status"/);
  assert.match(html, /data-tooltip="Install it yourself\.\nInstall bonefish manually\."/);
  assert.match(html, /data-tooltip="Not available here\.\nLinux only\."/);
  assert.match(html, /<span id="action-status-[^"]+" hidden>Install bonefish manually\.<\/span>/);
  assert.match(html, /<span id="action-status-[^"]+" hidden>Linux only\.<\/span>/);
});

test("Settings renders storage summary and per-folder size badges next to movable workspace folders", async () => {
  const { state } = await clientView();
  const { renderSettingsStorageSection } = await import("../dist/web/src/client/view/settings.js");
  const { renderWorkspaceLocationRows } = await import("../dist/web/src/client/view/workspace-location.js");
  const { renderConfigSetting } = await import("../dist/web/src/client/view/config-editor.js");
  const { clearStorageSummaryCache, ensureStorageSummary } = await import("../dist/web/src/client/operations-data.js");

  // Verify ensureStorageSummary invokes its targeted in-place callback instead of full re-render,
  // does not infinite-loop on error, and clears cleanly for retry.
  const prevFetch = globalThis.fetch;
  let fetchCalls = 0;
  let settledCalls = 0;
  globalThis.fetch = async () => {
    fetchCalls += 1;
    throw new Error("offline");
  };
  try {
    clearStorageSummaryCache();
    state.setupRun = null;
    state.workspaceMove = null;
    ensureStorageSummary("k1", () => { settledCalls += 1; });
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(fetchCalls, 1);
    assert.equal(settledCalls, 1);
    ensureStorageSummary("k1", () => { settledCalls += 1; });
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(fetchCalls, 1, "a failed key must not re-fetch on re-render");
    assert.equal(settledCalls, 1);
    clearStorageSummaryCache();
    ensureStorageSummary("k1", () => { settledCalls += 1; });
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(fetchCalls, 2, "clearing the cache allows retrying");
    assert.equal(settledCalls, 2);
  } finally {
    globalThis.fetch = prevFetch;
  }

  clearStorageSummaryCache();
  state.manifest = { id: "demo", pages: [] };
  state.usersWorkspacePath = "/users/wgs-extract";
  state.storageSummary = {
    appData: { path: "/app-data", bytes: 10 * 1024 ** 2 },
    runtime: { path: "/runtime/.pixi", bytes: 2 * 1024 ** 3 },
    workspace: { path: "/users/wgs-extract", bytes: 512 * 1024 ** 2 },
    totalBytes: 2 * 1024 ** 3 + 522 * 1024 ** 2,
    folders: {
      reference_library: { path: "/users/wgs-extract/reference", bytes: 256 * 1024 ** 2 },
    },
  };
  state.storageSummaryKey = JSON.stringify([state.usersWorkspacePath, []]);
  state.workspaceLocation = { workspaceRoot: "/users/wgs-extract", defaultRoot: "/users/wgs-extract", usingDefault: true };

  const summaryHtml = renderSettingsStorageSection();
  assert.match(summaryHtml, /Storage Used/);
  assert.match(summaryHtml, /2\.5 GB/);
  assert.match(summaryHtml, /10\.0 MB/);
  assert.match(summaryHtml, /2\.0 GB/);
  assert.match(summaryHtml, /512\.0 MB/);

  const wsHtml = renderWorkspaceLocationRows();
  assert.match(wsHtml, /data-workspace-storage-size>512\.0 MB</);

  const settingHtml = renderConfigSetting(
    { id: "wgs_settings", kind: "configEditor", label: "Settings" },
    { id: "ref_path", key: "reference_library", label: "Reference Data Library", kind: "path", moveContents: true },
    { pageID: "settings", sectionID: "settings-paths" },
  );
  assert.match(settingHtml, /data-folder-storage-size="reference_library"[^>]*>256\.0 MB</);
});

test("M18 inline groups retain placed actions", async () => {
  const { renderControls } = await clientView();
  const html = renderControls([{ id: "group", kind: "checkboxGroup", layout: "inline", options: [] }], {}, {}, new Map(), undefined, "", new Map([["group", "<button>Run placed action</button>"]]));
  assert.match(html, /<\/div><button>Run placed action<\/button>/);
});

for (const afterControl of ["first", "last"]) {
  test(`inline selection buttons render once when Select All follows the ${afterControl} group`, async () => {
    const { state, renderSection } = await clientView();
    const section = {
      id: "options", title: "Options", collapsible: false,
      controls: ["first", "last"].map((id) => ({ id, kind: "checkboxGroup", layout: "inline", options: [{ id, title: id }] })),
      actions: [
        { id: "select", title: "Select All", afterControl, checkSelection: { control: "first", kind: "all" } },
        { id: "clear", title: "Deselect All", checkSelection: { control: "first", kind: "none" } },
      ],
    };
    const page = { id: "page", title: "Page", sections: [section] };
    state.manifest = { id: "demo", pages: [page] };
    const html = renderSection(section, page);
    assert.deepEqual([...html.matchAll(/data-bulk="([^"]+)"/g)].map((m) => m[1]), ["all", "none"]);
    assert.match(html, /class="action-row"[\s\S]*data-bulk="all"[\s\S]*class="control-row-actions"[\s\S]*data-bulk="none"/);
  });
}

test("M18 null library facts are ignored", async () => {
  const { renderLibraryFacts } = await clientView();
  assert.match(renderLibraryFacts([null, { label: "CPU", value: "Ready" }]), /<dt>CPU<\/dt><dd>Ready<\/dd>/);
});

test("M18 collapsible sections retain section header actions", async () => {
  const { state, renderSection } = await clientView();
  state.uiMode = "advanced";
  const actions = ["back", "edit", "add"].map((id) => ({ id, title: id, inSectionHeader: true, setFields: { view: id } }));
  const section = { id: "entry", title: "Entry", actions };
  const page = { id: "library", title: "Library", sections: [section] };
  state.manifest = { id: "demo", pages: [page] };
  state.sectionExpansion = { "library/entry": true };
  const html = renderSection(section, page);
  const buttons = /<\/header>\s*<div class="section-header-actions">([\s\S]*?)<\/div>\s*<div class="section-body"/.exec(html)?.[1];
  assert.ok(buttons, "expanded header actions need a flex row before the body");
  assert.deepEqual([...buttons.matchAll(/data-action-id="([^"]+)"/g)].map((m) => m[1]), ["back", "edit", "add"]);
  assert.doesNotMatch(renderSection({ ...section, actions: [] }, page), /section-header-actions/);
});

test("Classic settings shows defaults in path inputs, adds Use Default after Choose, and omits Current workspace row", async () => {
  const { state } = await clientView();
  const { renderWorkspaceLocationRows } = await import("../dist/web/src/client/view/workspace-location.js");
  const {
    configSettingRestoreDefaultValue,
    normalizeConfigSettingInput,
    renderConfigSetting,
  } = await import("../dist/web/src/client/view/config-editor.js");

  state.bundleRootPath = "/app-data/WGSExtract";
  state.usersWorkspacePath = "/workspace/wgs-extract";
  state.labels = {
    ...state.labels,
    chooseButtonTitle: "Choose",
    workspaceLocationFolderLabel: "Change {{usersWorkspace}}",
    workspaceLocationMoveTitle: "Move",
    workspaceLocationUseDefaultTitle: "Use Default",
    workspaceLocationNote: "Holds settings.",
  };
  state.workspaceLocation = { workspaceRoot: "/workspace/wgs-extract", defaultRoot: "/workspace/wgs-extract", usingDefault: true };

  const wsHtml = renderWorkspaceLocationRows();
  assert.doesNotMatch(wsHtml, /data-workspace-location-current/);
  assert.match(wsHtml, /data-workspace-location-input[^>]*value="\/workspace\/wgs-extract"/);

  const control = { id: "wgs_settings", kind: "configEditor", label: "Settings" };
  const loc = { pageID: "settings", sectionID: "settings-paths" };
  const outSetting = {
    id: "out_dir",
    key: "output_directory",
    label: "Output Directory",
    kind: "path",
    defaultValue: "",
    placeholder: "{{inputs}}/WGSEv6",
    moveContents: true,
  };
  const refSetting = {
    id: "ref_path",
    key: "reference_library",
    label: "Reference Data Library",
    kind: "path",
    defaultValue: "{{usersWorkspace}}/reference",
    moveContents: true,
  };

  // Unset output directory shows its default in the input box and disables Use Default.
  state.configValues["wgs_settings.out_dir"] = "";
  const outDefaultHtml = renderConfigSetting(control, outSetting, loc);
  assert.match(outDefaultHtml, /value="\{\{inputs\}\}\/WGSEv6"/);
  assert.match(outDefaultHtml, /data-config-path-prompt="wgs_settings:out_dir"[\s\S]*data-config-path-default="wgs_settings:out_dir" disabled/);

  // Custom output directory enables Use Default.
  state.configValues["wgs_settings.out_dir"] = "/volumes/dna/out";
  const outCustomHtml = renderConfigSetting(control, outSetting, loc);
  assert.match(outCustomHtml, /value="\/volumes\/dna\/out"/);
  assert.match(outCustomHtml, /data-config-path-default="wgs_settings:out_dir">Use Default</);

  // Reference library at default disables Use Default; custom path enables it.
  state.configValues["wgs_settings.ref_path"] = "/workspace/wgs-extract/reference";
  const refDefaultHtml = renderConfigSetting(control, refSetting, loc);
  assert.match(refDefaultHtml, /value="\{\{usersWorkspace\}\}\/reference"/);
  assert.match(refDefaultHtml, /data-config-path-default="wgs_settings:ref_path" disabled/);

  state.configValues["wgs_settings.ref_path"] = "/volumes/dna/ref";
  const refCustomHtml = renderConfigSetting(control, refSetting, loc);
  assert.match(refCustomHtml, /data-config-path-default="wgs_settings:ref_path">Use Default</);

  const roots = { bundle: state.bundleRootPath, users: state.usersWorkspacePath };
  assert.equal(configSettingRestoreDefaultValue(outSetting, roots), "");
  assert.equal(configSettingRestoreDefaultValue(refSetting, roots), "/workspace/wgs-extract/reference");
  assert.equal(normalizeConfigSettingInput(outSetting, "{{inputs}}/WGSEv6"), "");
  assert.equal(normalizeConfigSettingInput(outSetting, "/volumes/dna/out"), "/volumes/dna/out");
});

test("Settings places Expand all just above Setup and tracks Setup + Standard UI Options expansion", async () => {
  const { state, renderPage } = await clientView();
  state.uiMode = "advanced";
  state.labels = {
    ...state.labels,
    sectionExpandAllLabel: "Expand all",
    sectionCollapseAllLabel: "Collapse all",
    setupTitle: "Setup",
    standardOptionsSectionTitle: "Standard UI Options",
  };
  const settingsPage = {
    id: "settings",
    title: "Settings",
    summary: "Configure.",
    sections: [
      { id: "report-issue", title: "Report Issue", collapsed: true, controls: [], actions: [] },
    ],
  };
  state.manifest = {
    id: "demo",
    pages: [settingsPage],
    setup: { steps: [{ id: "tool", kind: "pathTool", label: "Tool", value: "x" }] },
  };
  state.setupRun = { status: "ok", results: [] };
  state.setupExpanded = false;

  const collapsedHtml = renderPage(settingsPage);
  assert.ok(
    collapsedHtml.indexOf("storage-summary-card") < collapsedHtml.indexOf("data-expand-all-sections")
      && collapsedHtml.indexOf("data-expand-all-sections") < collapsedHtml.indexOf("setup-status-card"),
    "Expand all sits between Storage Used and Setup",
  );
  assert.match(collapsedHtml, /data-expand-all-mode="expand">Expand all</);

  // Expanding Setup, Standard UI Options, and manifest sections flips Expand all to Collapse all.
  state.setupExpanded = true;
  state.sectionExpansion["settings/standard-ui-options"] = true;
  state.sectionExpansion["settings/report-issue"] = true;
  const expandedHtml = renderPage(settingsPage);
  assert.match(expandedHtml, /data-expand-all-mode="collapse">Collapse all</);

  // Collapsing Setup alone flips the button back to Expand all.
  state.setupExpanded = false;
  assert.match(renderPage(settingsPage), /data-expand-all-mode="expand">Expand all</);
});

test("Setup renders Intended use dropdown with Personal selected by default and New UI tooltip", async () => {
  const { state, renderSetupStatusSection } = await clientView();
  state.manifest = { id: "demo", pages: [], setup: { steps: [] } };
  const html = renderSetupStatusSection();
  assert.match(html, /for="setup-use-type-picker">Intended use/);
  assert.match(html, /Some optional third-party programs and reference datasets are licensed only for personal or academic use\. This is your own statement, stays on this computer, and takes effect right away\./);
  assert.match(html, /<option value="personal" selected>Personal<\/option>/);
  assert.match(html, /<option value="academic" >Academic<\/option>/);
  assert.match(html, /<option value="commercial" >Commercial<\/option>/);
});
