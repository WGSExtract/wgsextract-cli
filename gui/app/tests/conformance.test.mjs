import assert from "node:assert/strict";
import path from "node:path";
import test, { before, describe } from "node:test";
import { fileURLToPath } from "node:url";
import { mkdir, mkdtemp, readFile, rm, stat, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { parseJsonWithComments } from "../dist/shared/json-comments.js";
import { conditionMatches, disabledReason, displayCommand, hydrateRows, isActionVisible, isSectionVisible, missingPlaceholders } from "../dist/shared/rendering.js";
import { readsLastResultDocument } from "../dist/shared/last-result-documents.js";
import { commandContextFromState } from "../dist/shared/rendering-context.js";
import { currentSetupPlatform } from "../dist/shared/setup-platforms.js";
import { ensureWgsextractd } from "../scripts/wgsextractd-bin.mjs";
import { loadLocalizedBundleFixture as loadLocalizedBundle } from "./manifest-fixture.mjs";
import { exampleBundleCopy } from "./example-bundle.mjs";
import { runTestBundle } from "./support/test-bundle-runner.mjs";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const conformanceBundleRoot = path.join(repoRoot, "tests/conformance/basic-bundle");
const wgsExtractBundleRoot = path.join(repoRoot, "examples/WGSExtract");
let cachedDaemon;
let cachedWgsExtractBundle;

function loadReadOnlyWgsExtractBundle() {
  cachedWgsExtractBundle ??= loadLocalizedBundle("en", repoRoot, wgsExtractBundleRoot);
  return cachedWgsExtractBundle;
}

describe("#1680 data source plans", { concurrency: true }, () => {
  before(() => {
    cachedDaemon = ensureWgsextractd();
  });

  for (const planPath of [
    path.join(repoRoot, "../scripts/installlab/gui/wgsextract-plan.json"),
    path.join(wgsExtractBundleRoot, "test-plans/fresh-install-default-hg19-test-genome.json"),
  ]) {
    test(`#1680: ${path.basename(planPath)} data sources resolve against the current app`, async (t) => {
      const daemonPath = cachedDaemon ?? (cachedDaemon = ensureWgsextractd());
      const bundleRoot = await exampleBundleCopy(t);
      const dir = path.dirname(bundleRoot);
      const workspaceURL = path.join(dir, "workspace");
      const plan = parseJsonWithComments(await readFile(planPath, "utf8"));
      const dsPlanPath = path.join(dir, "ds-plan.json");
      const reportPath = path.join(dir, "ds-report.json");
      const logPath = path.join(dir, "ds.log");
      await writeFile(dsPlanPath, JSON.stringify({ ...plan, steps: plan.steps.filter((step) => step.kind === "dataSource") }));
      const { status, report } = await runTestBundle({
        daemonPath,
        args: [
          "test-bundle", "--dry-run", "--quiet",
          "--plan", dsPlanPath, "--workspace", workspaceURL,
          "--report", reportPath, "--log", logPath,
          bundleRoot,
        ],
        reportPath,
        logPath,
      });
      const failed = report.steps.find((step) => step.status === "failed");
      assert.equal(status, 0, failed && `${failed.id}: ${failed.error}`);
      assert.equal(report.status, "passed", failed && `${failed.id}: ${failed.error}`);
    });
  }
});

function assertWgsExtractReleaseCompatible(tag, pages) {
  const match = /^v(\d+)\.(\d+)\.(\d+)$/.exec(tag);
  assert.ok(match, `Invalid bundled WGSExtract CLI release tag: ${tag}`);
  const [major, minor, patch] = match.slice(1).map(Number);
  const supportsNewFeatures = major > 0 || minor > 6 || (minor === 6 && patch >= 4);
  const newFormats = new Set([
    "ancestry_v2ab", "ancestry_v2cd", "ancestry_v2e", "myheritage_v3",
    "aadr_1240k", "aadr_ho", "aadr_1240k_ho", "aadr_2m",
  ]);
  const newSettings = new Set(["atomic_outputs", "keep_awake", "temp_directory", "log_dir"]);
  const newFlags = new Set([
    "--poz", "--ybrowse", "--fastq", "--bins", "--scatter", "--indel-manifest", "--keep-fastq",
    "--min-gq", "--min-dp", "--strand-ambiguous", "--resolve-rsids", "--no-assume-hom-ref",
    "--exclude-filtered", "--call-reasons", "--aadr-sample-id", "--aadr-sex",
  ]);
  const features = [];
  function inspect(value) {
    if (typeof value === "string") {
      if (value.includes(".post-v063.") || newFormats.has(value) || newSettings.has(value) || newFlags.has(value)) {
        features.push(value);
      }
    } else if (value && typeof value === "object") {
      for (const child of Object.values(value)) inspect(child);
    }
  }
  inspect(pages);
  assert.ok(supportsNewFeatures || features.length === 0,
    `Post-v0.6.3 GUI controls/actions/formats require bundled CLI >= v0.6.4; found ${tag}: ${features.slice(0, 5).join(", ")}. Land the real release bump before merging.`);
}

test("WGSExtract post-v0.6.3 controls/actions/formats require a v0.6.4-or-newer bundle pin", async () => {
  const manifest = parseJsonWithComments(await readFile(path.join(wgsExtractBundleRoot, "manifest.json"), "utf8"));
  const pages = await Promise.all(manifest.pages.map(async (file) =>
    parseJsonWithComments(await readFile(path.join(wgsExtractBundleRoot, "pages", file), "utf8"))));
  const tag = (await readFile(path.join(wgsExtractBundleRoot, "scripts/wgsextract-release-tag.txt"), "utf8")).trim();
  assertWgsExtractReleaseCompatible(tag, pages);
});

test("WGSExtract release conformance rejects unsupported features without blocking older pages", () => {
  const pages = [{ sections: [{ controls: [{ label: "controls.fastq.post-v063.multiqc-file.label" }] }] }];
  assert.throws(() => assertWgsExtractReleaseCompatible("v0.6.3", pages), /require bundled CLI >= v0.6.4/);
  assert.throws(() => assertWgsExtractReleaseCompatible("v0.6.3", [{ options: [{ id: "aadr_1240k" }] }]), /require bundled CLI/);
  assert.doesNotThrow(() => assertWgsExtractReleaseCompatible("v0.6.3", [{ id: "original-page" }]));
  assert.doesNotThrow(() => assertWgsExtractReleaseCompatible("v0.6.4", pages));
  assert.doesNotThrow(() => assertWgsExtractReleaseCompatible("v0.7.0", pages));
});

test("WGSExtract v0.17.2 controls start unset and platform-limited sections hide on Windows", async () => {
  const bundle = await loadReadOnlyWgsExtractBundle();
  const pages = bundle.manifest.pages;
  const sections = pages.flatMap((page) => page.sections ?? []);
  const controls = sections.flatMap((section) => section.controls ?? []);
  for (const id of ["deepvariant_model", "methylation_context", "methylation_5hmc", "methylation_combine_strands", "y_str_panel"]) {
    const control = controls.find((candidate) => candidate.id === id);
    assert.ok(control, `${id} exists`);
    assert.equal(control.value, undefined, `${id} has no default value`);
    assert.equal(control.options[0].id, "", `${id} starts on its unset choice`);
    assert.equal(control.options.some((option) => option.selected), false, `${id} selects nothing`);
  }
  const yTree = controls.find((candidate) => candidate.id === "yleaf_tree");
  assert.equal(yTree.kind, "checkboxGroup");
  assert.deepEqual(yTree.options.filter((option) => option.selected).map((option) => option.id), ["yfull"]);
  assert.match(yTree.options.find((option) => option.id === "ftdna")?.tooltip ?? "", /non-commercial/i);
  const mitoTree = controls.find((candidate) => candidate.id === "haplogrep_tree");
  assert.equal(mitoTree.kind, "checkboxGroup");
  assert.deepEqual(mitoTree.options.filter((option) => option.selected).map((option) => option.id), ["yfull-mtree-rcrs", "phylotree-fu-rcrs"]);
  assert.match(mitoTree.options.find((option) => option.id === "mitotree-rcrs")?.tooltip ?? "", /non-commercial/i);
  assert.ok(controls.find((control) => control.id === "deepvariant_model").options.some((option) => option.id === "ONT_R104"));

  const context = { fieldValues: { bam_path: "/tmp/sample.bam" }, checkedOptions: {}, configValues: {}, rowValues: {}, bundleRootPath: "/bundle" };
  const calling = sections.find((section) => section.id === "variant-calling");
  const callCommand = displayCommand(calling.actions.find((action) => action.id === "vcf-call").command, context);
  const deepVariantCommand = displayCommand(calling.actions.find((action) => action.id === "vcf-deepvariant").command, context);
  assert.ok(!/--ont|--long-read|--caller|--tandem-repeats|--merge|--reference-evidence=gvcf/.test(callCommand), callCommand);
  assert.ok(!/--ont|--model-type/.test(deepVariantCommand), deepVariantCommand);

  const methylation = sections.find((section) => section.id === "methylation");
  const pileup = displayCommand(methylation.actions[0].command, context);
  assert.ok(!/--context|5hmc|combine-strands/.test(pileup), pileup);

  assert.deepEqual(methylation.visibleWhen, [{ placeholder: "hostPlatform", notEquals: "windows" }]);
  assert.equal(isSectionVisible(methylation, context), currentSetupPlatform() !== "windows");
  // Clair3 is a Variant Calling matrix row, greyed out where it can't run rather than hidden.
  assert.equal(sections.some((section) => section.id === "clair3"), false);
  assert.ok(calling.actions.some((action) => action.id === "vcf-clair3"));
  assert.equal(isSectionVisible(calling, context), true);
  assert.equal(conditionMatches({ placeholder: "hostPlatform", equals: currentSetupPlatform() }, context), true);
});

test("#629: ACMG classes run only once research use is ticked and confirmed", async () => {
  const bundle = await loadReadOnlyWgsExtractBundle();
  const sections = bundle.manifest.pages.flatMap((page) => page.sections ?? []);
  const annotations = sections.find((section) => section.id === "more-annotations");
  const action = annotations.actions.find((candidate) => candidate.id === "vcf-acmg");
  const context = (checked) => ({
    fieldValues: { vcf_path: "/tmp/sample_vep.vcf.gz" },
    checkedOptions: checked ? { acmg_research: "--research-acmg" } : {},
    configValues: {}, rowValues: {}, bundleRootPath: "/bundle",
  });

  assert.match(disabledReason(action, context(false)) ?? "", /research use only, not a diagnosis/);
  assert.equal(disabledReason(action, context(true)), undefined);
  assert.match(action.confirm.message, /not a diagnosis/);
  assert.match(displayCommand(action.command, context(true)), /health acmg --vcf-input \/tmp\/sample_vep\.vcf\.gz --research-acmg/);
  assert.doesNotMatch(displayCommand(action.command, context(false)), /--research-acmg/);
  assert.equal(isActionVisible(action, context(true)), currentSetupPlatform() !== "windows");
});

test("PR #530 review and #528: WGSExtract's bug report preview and GitHub report target the app's last run, never themselves", async () => {
  const bundle = await loadReadOnlyWgsExtractBundle();
  const section = bundle.manifest.pages.flatMap((page) => page.sections ?? []).find((candidate) => candidate.id === "report-issue");
  const paths = { last: "/w/.last-results/last.json", lastFailed: "/w/.last-results/last-failed.json" };
  const shown = (lastFailedChecked, lastResultDocumentPaths) => {
    const context = { fieldValues: { report_description: "Crashed" }, checkedOptions: { report_last_failed: lastFailedChecked ? "--last-failed" : "" }, configValues: {}, rowValues: {}, lastResultDocumentPaths };
    const visible = section.actions.filter((action) => isActionVisible(action, context));
    assert.deepEqual(visible.map((action) => action.title), ["Preview Bug Report", "Open Bug Report on GitHub"]);
    assert.ok(visible.every(readsLastResultDocument));
    // #528: opening the browser is only offered behind a confirmation saying that GitHub receives the report but no issue is created until the user submits it.
    assert.equal(visible[0].confirm, undefined);
    assert.match(visible[1].confirm.message, /GitHub receives the report text in the link\. No issue is created until/);
    const [preview, open] = visible.map((action) => displayCommand(action.command, context).replace(/^\S+ /, ""));
    // contract: --open is the CLI's only way to open the browser without its terminal prompt.
    assert.equal(open, preview.replace("--print", "--open"));
    return preview;
  };

  assert.equal(shown(false, paths), `report-issue --print --run ${paths.last} --description Crashed`);
  assert.equal(shown(true, paths), `report-issue --print --run ${paths.lastFailed} --description Crashed`);
  // Before the app has run anything, the CLI's own record is the only one.
  assert.equal(shown(false, {}), "report-issue --print --description Crashed");
  assert.equal(shown(true, {}), "report-issue --print --last-failed --description Crashed");
});

test("#1138: CLI bug reports are disabled until setup succeeds, pointing to Setup's own Report a Problem", async () => {
  const bundle = await loadReadOnlyWgsExtractBundle();
  const section = bundle.manifest.pages.flatMap((page) => page.sections ?? []).find((candidate) => candidate.id === "report-issue");
  for (const status of [undefined, "running", "failed", "ok", "warning"]) {
    for (const lastFailed of [false, true]) {
      const context = commandContextFromState({
        manifest: bundle.manifest,
        setupRun: status ? { status } : undefined,
        checkedOptions: { report_last_failed: lastFailed ? "--last-failed" : "" },
      });
      const actions = section.actions.filter((action) => isActionVisible(action, context));
      assert.equal(actions.length, 2);
      for (const action of actions) {
        const reason = disabledReason(action, context);
        if (status === "ok" || status === "warning") {
          assert.equal(reason, undefined);
        } else {
          assert.match(reason, /needs WGS Extract tools, which setup installs/);
          assert.match(reason, /use Report a Problem in the Setup section/);
        }
      }
    }
  }
});

test("#1138: bug reports remain available when setup targets only other platforms", async () => {
  const bundle = structuredClone(await loadReadOnlyWgsExtractBundle());
  const otherPlatform = currentSetupPlatform() === "windows" ? "linux" : "windows";
  bundle.manifest.setup.steps = bundle.manifest.setup.steps.map((step) => ({ ...step, platforms: [otherPlatform] }));
  const section = bundle.manifest.pages.flatMap((page) => page.sections ?? []).find((candidate) => candidate.id === "report-issue");
  const context = commandContextFromState({ manifest: bundle.manifest });
  for (const action of section.actions.filter((action) => isActionVisible(action, context))) {
    assert.equal(disabledReason(action, context), undefined);
  }
});

test("conformance bundle preserves shared runtime semantics in TypeScript", async () => {
  const bundle = await loadLocalizedBundle("en", repoRoot, conformanceBundleRoot, conformanceBundleRoot);
  const { manifest } = bundle;

  assert.equal(manifest.id, "conformance-basic");
  assert.equal(manifest.displayName, "Conformance Basic");
  assert.equal(manifest.summary, "Exercises common bundle runtime semantics.");
  assert.equal(manifest.textIcon, "🧪");
  assert.equal(manifest.sidebarIconStyle, "emoji");
  assert.equal(manifest.terminalTextDirection, "ltr");
  assert.deepEqual(manifest.pages.map((page) => page.id), ["main"]);
  assert.equal(manifest.pages[0].title, "Main");
  assert.equal(manifest.pages[0].sidebarGroup, "Main Group");
  assert.equal(manifest.setup.steps[0].label, "Install dependencies");

  assert.deepEqual(
    manifest.exitCodeReference.find((entry) => entry.code === 7),
    { code: 7, title: "Custom warning", summary: "A custom warning exit code.", severity: "warning" },
  );
  assert.equal(manifest.exitCodeReference.find((entry) => entry.code === 127).title, "Command not found");

  const section = manifest.pages[0].sections[0];
  const input = section.controls.find((control) => control.id === "input_path");
  const refs = section.controls.find((control) => control.id === "refs");
  const settings = section.controls.find((control) => control.id === "settings");
  const run = section.actions.find((action) => action.id === "run");

  assert.equal(input.label, "Input BAM");
  assert.equal(input.value, "/tmp/input.bam");
  assert.equal(settings.configFile.path, "{{bundleWorkspace}}/settings/config.toml");
  assert.equal(settings.configFile.bootstrap.mode, "createIfMissing");
  assert.equal(settings.settings[0].key, "output_dir");
  assert.equal(bundle.fieldValues.input_path, "/tmp/input.bam");
  assert.equal(bundle.configValues["settings.out_dir"], "out");

  const rows = hydrateRows(refs);
  assert.deepEqual(rows, [
    {
      id: "hg38",
      title: "GRCh38",
      values: { code: "hs38", status: "installed" },
      status: "installed",
      tags: [{ id: "recommended", title: "Recommended", style: "primary" }],
      tooltip: undefined,
    },
  ]);

  const context = {
    fieldValues: { input_path: "/tmp/input.bam", "library.ready": "true" },
    checkedOptions: {},
    configValues: { out_dir: "out" },
    rowValues: { ...rows[0].values, id: rows[0].id, status: rows[0].status, locked: "false" },
    bundleRootPath: conformanceBundleRoot,
  };

  assert.equal(conditionMatches(run.visibleWhen[0], context), true);
  assert.equal(conditionMatches(run.disabledWhen[0], context), false);
  assert.equal(displayCommand(run.command, context), "tool run /tmp/input.bam out");

  const rowAction = refs.rowActions[0];
  assert.equal(conditionMatches(rowAction.visibleWhen[0], context), true);
  assert.equal(conditionMatches(rowAction.disabledWhen[0], context), false);
  assert.equal(displayCommand(rowAction.command, context), "tool verify hs38 /tmp/input.bam");
});

test("conformance bundle applies requested localization overlays in TypeScript", async () => {
  const bundle = await loadLocalizedBundle("es", repoRoot, conformanceBundleRoot, conformanceBundleRoot);

  assert.equal(bundle.localizationCode, "es");
  assert.equal(bundle.manifest.displayName, "Conformidad básica");
  assert.equal(bundle.manifest.pages[0].title, "Principal");
  assert.equal(bundle.manifest.pages[0].sections[0].actions[0].title, "Ejecutar flujo");
  assert.equal(bundle.manifest.summary, "Ejercita semánticas comunes de ejecución de paquetes.");
});

test("WGSExtract exposes My Genomes and reference genome library controls in TypeScript", async () => {
  const bundle = await loadReadOnlyWgsExtractBundle();
  const library = bundle.manifest.pages.find((page) => page.id === "library");
  const settingsPage = bundle.manifest.pages.find((page) => page.id === "settings");

  assert.ok(library, "library page exists");
  assert.ok(settingsPage, "settings page exists");
  assert.equal(library.sidebarPlacement, "bottom");
  assert.equal(settingsPage.sidebarPlacement, "bottom");
  const libraryPaths = library.sections.find((section) => section.id === "library-paths");
  assert.ok(libraryPaths, "library paths section exists");
  assert.ok(libraryPaths.controls.find((control) => control.id === "ref_path"), "reference data path control exists");
  const genomesPage = bundle.manifest.pages.find((page) => page.id === "reference-genomes");
  assert.ok(genomesPage, "reference genomes page exists");
  assert.equal(genomesPage.sidebarPlacement, "bottom");
  assert.ok(genomesPage.sections.find((section) => section.id === "genome-management"), "genome management moved to Reference Genomes");
  assert.ok(!library.sections.some((section) => section.id === "genome-management"));
  const datasets = bundle.manifest.pages.find((page) => page.id === "datasets");
  assert.equal(datasets.title, "My Genomes");
  // My Genomes leads the sidebar, and the entry picked there names the selection badge above BASIC/ADVANCED.
  assert.equal(datasets.sidebarPlacement, "top");
  assert.equal(datasets.advancedOnly, undefined);
  assert.equal(bundle.manifest.selection.field, "mygenomes_entry_name");
  assert.equal(bundle.manifest.selection.page, "datasets");
  assert.deepEqual(bundle.manifest.selection.clearFields, ["mygenomes_entry"]);
  const selectAction = datasets.sections.find((section) => section.id === "mygenomes-library").controls
    .find((control) => control.id === "mygenomes_entries").rowActions.find((action) => action.id === "mygenomes-select");
  assert.deepEqual(Object.keys(selectAction.setFields).filter((id) => !id.startsWith("mygenomes_")).sort(),
    ["bam_path", "chip_file", "fastq_r1", "fastq_r2", "vcf_path"]);
  const pageOrder = bundle.manifest.pages.map((page) => page.id);
  assert.equal(pageOrder[0], "datasets", "My Genomes sits first");
  // Common Tasks (including Explore/Workflows) come before By File Type, followed by Reference/Tools/Settings.
  assert.deepEqual(pageOrder.slice(1, pageOrder.indexOf("reference-genomes")), [
    "origins", "dna-test-files", "cfasta", "workflows",
    "fastq", "extract-fastq", "info-bam", "extract", "vcf", "extract-vcf", "raw", "extract-raw",
  ]);
  const taskAndFilePages = bundle.manifest.pages.slice(1, pageOrder.indexOf("reference-genomes"));
  assert.deepEqual(taskAndFilePages.map((page) => [page.sidebarGroup, page.tabGroupTitle ?? page.title, page.title]), [
    ["Common Tasks", "Origins", "Origins"],
    ["Common Tasks", "Microarray RAW", "Microarray RAW"],
    ["Common Tasks", "Consensus FASTA", "Consensus FASTA"],
    ["Common Tasks", "Workflows", "Workflows"],
    ["By File Type", "FASTQ", "Analyze & Report"], ["By File Type", "FASTQ", "Extract & Transform"],
    ["By File Type", "BAM / CRAM", "Analyze & Report"], ["By File Type", "BAM / CRAM", "Extract & Transform"],
    ["By File Type", "VCF / gVCF", "Analyze & Report"], ["By File Type", "VCF / gVCF", "Extract & Transform"],
    ["By File Type", "RAW / cFASTA", "Analyze & Report"], ["By File Type", "RAW / cFASTA", "Extract & Transform"],
  ]);
  // Each Analyze & Report page leads with `inspect` (or `microarray identify` for microarray RAW).
  for (const [id, expected] of [
    ["fastq", ["inspect", "--input", "{{fastq_r1}}"]],
    ["info-bam", ["inspect", "--input", "{{bam_path}}"]],
    ["vcf", ["inspect", "--input", "{{vcf_path}}"]],
    ["raw", ["microarray", "identify", "--input", "{{chip_file}}"]],
  ]) {
    const first = bundle.manifest.pages.find((page) => page.id === id).sections.flatMap((section) => section.actions ?? [])[0];
    assert.deepEqual(first.command.arguments.slice(0, expected.length), expected, id);
  }
  // Basecalling reads POD5 signal and writes reads: it is FASTQ work, not microarray RAW.
  const sectionIds = (id) => bundle.manifest.pages.find((page) => page.id === id).sections.map((section) => section.id);
  assert.ok(sectionIds("extract-fastq").includes("basecall"));
  assert.ok(!sectionIds("extract-raw").includes("basecall"));
  // Consensus FASTA (.cfa) is its own task, Generate cFASTA, from a BAM/CRAM (calling its gVCF first, in one
  // `consensus cfasta` run) or a gVCF; the .cfa itself (a RAW file) goes back to a gVCF on RAW: Extract & Transform.
  const cfaCommands = (id) => bundle.manifest.pages.find((page) => page.id === id).sections
    .find((section) => section.id === "consensus-fasta").actions.map((action) => action.command.arguments.slice(0, 4).join(" "));
  assert.deepEqual(cfaCommands("cfasta"), ["consensus cfasta --input {{selectedPath.cfasta_input_source}}"]);
  assert.deepEqual(cfaCommands("extract-raw"), ["consensus to-gvcf --input {{cfa_fasta_input}}"]);
  assert.ok(!sectionIds("extract").includes("consensus-fasta"));
  assert.ok(!sectionIds("extract-vcf").includes("consensus-fasta"));
  const cfasta = bundle.manifest.pages.find((page) => page.id === "cfasta");
  assert.equal(cfasta.sidebarGroup, "Common Tasks");
  assert.deepEqual(cfasta.sections[0].controls.find((control) => control.id === "cfasta_input_source").options.map((option) => option.id),
    ["bam_path", "vcf_path"]);
  // Gene Region BED is a Workflows section, and the viewers stay just before Workflows in Explore.
  const workflows = bundle.manifest.pages.find((page) => page.id === "workflows");
  assert.ok(sectionIds("workflows").includes("panel"));
  assert.equal(workflows.viewerNavigationBefore, true);
  // Advanced mode opens every collapsible section collapsed: none starts open.
  const openSections = bundle.manifest.pages.flatMap((page) => (page.sections ?? []).filter((section) => section.collapsible === "open").map((section) => `${page.id}/${section.id}`));
  assert.deepEqual(openSections, []);
  const datasetPaths = datasets.sections.find((section) => section.id === "dataset-paths");
  assert.equal(datasetPaths.title, "Library Paths");
  const myGenomesControl = datasetPaths.controls.find((control) => control.id === "mygenomes_library");
  assert.equal(myGenomesControl.label, "My Genomes Library Path");
  assert.equal(myGenomesControl.kind, "path");
  const referenceGenomePaths = genomesPage.sections.find((section) => section.id === "reference-genome-paths");
  // Library Paths show in Basic, on all three library pages.
  for (const section of [libraryPaths, datasetPaths, referenceGenomePaths]) {
    assert.equal(section.advancedOnly, undefined, section.id);
  }
  assert.equal(referenceGenomePaths.controls[0].id, "reference_genome_library");
  assert.equal(referenceGenomePaths.controls[0].label, "Reference Genomes Library Path");
  const genomeTable = genomesPage.sections.find((section) => section.id === "genome-management").controls[0];
  assert.deepEqual(genomeTable.dataSource.transform, { module: "transforms/reference-genomes.mjs", export: "items" });

  const databaseTools = library.sections.find((section) => section.id === "databases-tools");
  assert.ok(databaseTools, "databases and tools section exists");
  const refDataTable = databaseTools.controls.find((control) => control.id === "reference_data");
  assert.ok(refDataTable, "reference data table control exists");
  assert.equal(refDataTable.kind, "libraryList");
  assert.equal(refDataTable.dataSource.path, "scripts/run-wgsextract.sh");
  assert.deepEqual(refDataTable.dataSource.arguments, ["--json", "ref", "status"]);
  assert.deepEqual(refDataTable.dataSource.optionalArguments, [["--ref", "{{ref_path}}"], ["--mygenomes-library", "{{mygenomes_library}}"]]);
  assert.deepEqual(refDataTable.dataSource.transform, { module: "transforms/reference-data.mjs", export: "items" });
  assert.ok(refDataTable.rowActions.find((action) => action.id === "annotation-vcf-download"));
  assert.ok(refDataTable.rowActions.find((action) => action.id === "dbsnp-hg38-download"));
  assert.ok(refDataTable.rowActions.find((action) => action.id === "dbsnp-hg19-download"));
  assert.ok(refDataTable.rowActions.find((action) => action.id === "dbsnp-t2t-download"));
  assert.ok(refDataTable.rowActions.find((action) => action.id === "spliceai-download"));
  assert.ok(refDataTable.rowActions.find((action) => action.id === "alphamissense-download"));
  assert.ok(refDataTable.rowActions.find((action) => action.id === "pharmgkb-download"));
  assert.equal(
    library.sections.some((section) => section.id === "test-dataset"),
    false,
  );
  const testDataset = datasets.sections.find((section) => section.id === "test-dataset");
  assert.equal(testDataset.dataSource.path, "scripts/run-wgsextract.sh");
  assert.deepEqual(testDataset.dataSource.arguments, ["ref", "status", "--values"]);
  assert.ok(!refDataTable.rowActions.some((action) => action.id.startsWith("test-")));
  assert.ok(datasets.sections.find((section) => section.id === "example-datasets"), "Example Datasets are on Datasets");
  const downloadAction = testDataset.actions.find((action) => action.id === "test-dataset-download");
  assert.ok(downloadAction, "test genome download action exists");
  const libraryArguments = [["--ref", "{{ref_path}}"], ["--mygenomes-library", "{{mygenomes_library}}"]];
  assert.deepEqual(downloadAction.command.arguments, ["library", "examples", "--test-genome", "--install"]);
  assert.deepEqual(downloadAction.command.optionalArguments, libraryArguments);
  const deleteAction = testDataset.actions.find((action) => action.id === "test-dataset-delete");
  assert.ok(deleteAction, "test genome delete action exists");
  assert.deepEqual(deleteAction.command.arguments, ["library", "examples", "--test-genome", "--delete"]);
  assert.deepEqual(deleteAction.command.optionalArguments, libraryArguments);
  assert.ok(deleteAction.confirm);

  const installStep = bundle.manifest.setup.steps.find((step) => step.id === "install-wgsextract");
  assert.equal(installStep.toolName, "WGS Extract CLI");
  assert.equal(installStep.toolVersion, "v0.17.2");
  assert.equal(installStep.toolVersionFile, "scripts/wgsextract-release-tag.txt");
  assert.equal(bundle.manifest.setup.initialInstallSizeGB, 6);

  const settings = settingsPage.sections.find((section) => section.id === "settings-paths").controls[0];
  assert.equal(settings.configFile.path, "{{usersWorkspace}}/config.toml");
  const myGenomesSetting = settings.settings.find((setting) => setting.id === "mygenomes_library");
  assert.equal(myGenomesSetting.key, "mygenomes_library");
  assert.ok(!settings.settings.some((setting) => setting.key === "dataset_library"));
  assert.ok(!settings.settings.some((setting) => setting.key === "genome_library"));
  const referenceGenomeSetting = settings.settings.find((setting) => setting.id === "reference_genome_library");
  assert.equal(referenceGenomeSetting.key, "reference_genome_library");
  assert.equal(referenceGenomeSetting.label, "Reference Genomes Library");
  const bamPath = bundle.manifest.pages
    .find((page) => page.id === "info-bam")
    .sections[0].controls.find((control) => control.id === "bam_path");
  assert.equal(bamPath.defaultDirectory, "{{mygenomes_library}}");
  const fastqAlign = bundle.manifest.pages
    .find((page) => page.id === "extract-fastq")
    .sections.find((section) => section.id === "fastq-align")
    .actions.find((action) => action.id === "align");
  assert.equal(fastqAlign.estimatedDurationMinutes, 540);
  assert.deepEqual(fastqAlign.precheck, {
    diskSpaceGB: "{{fastq_r1.fileSizeGB}} * 8",
    diskSpacePath: "{{out_dir}}",
  });
  const calculateCoverage = bundle.manifest.pages
    .find((page) => page.id === "info-bam")
    .sections.find((section) => section.id === "coverage")
    .actions.find((action) => action.id === "calculate-coverage");
  assert.equal(calculateCoverage.estimatedDurationMinutes, 120);
  const variantCalling = bundle.manifest.pages
    .find((page) => page.id === "extract")
    .sections.find((section) => section.id === "variant-calling");
  const callAction = variantCalling.actions.find((action) => action.id === "vcf-call");
  assert.equal(callAction.command.executable, "{{bundleRoot}}/scripts/run-wgsextract.sh");
  assert.deepEqual(callAction.command.arguments.slice(0, 3), ["call", "all", "--input"]);
  assert.equal(callAction.estimatedDurationMinutes, 68);
  // Per-command inputs are chosen on each command's page, and Haplogrep ships with the CLI.
  for (const removed of ["ref_fasta", "vcf_path", "mother_vcf_path", "father_vcf_path", "haplogrep_path"]) {
    assert.equal(settings.settings.some((setting) => setting.id === removed), false, removed);
  }
  const outputDirectory = settings.settings.find((setting) => setting.id === "out_dir");
  assert.equal(outputDirectory.placeholder, "{{inputs}}/WGSEv6");
  const microarrayAction = bundle.manifest.pages
    .find((page) => page.id === "dna-test-files")
    .sections.find((section) => section.id === "microarray-formats")
    .actions.find((action) => action.id === "microarray-generate");
  assert.equal(microarrayAction.command.executable, "{{bundleRoot}}/scripts/run-wgsextract.sh");
  // Reference genome is automatically resolved from the BAM/CRAM header, so Microarray has no ref_fasta selector or --ref flag.
  assert.equal(microarrayAction.command.optionalArguments.some((args) => args.includes("--ref")), false);
  const microarrayRefControl = bundle.manifest.pages
    .find((page) => page.id === "dna-test-files")
    .sections.filter((section) => section.id.startsWith("microarray-"))
    .flatMap((section) => section.controls ?? [])
    .find((control) => control.id === "ref_fasta");
  assert.equal(microarrayRefControl, undefined);
  assert.equal(
    conditionMatches(microarrayAction.disabledWhen[0], {
      fieldValues: { microarray_input_source: "bam_path", bam_path: "sample.cram.crai" },
      checkedOptions: {},
      configValues: {},
      rowValues: {},
      bundleRootPath: wgsExtractBundleRoot,
    }),
    true,
  );
  assert.equal(
    conditionMatches(microarrayAction.disabledWhen[0], {
      fieldValues: { microarray_input_source: "bam_path", bam_path: "sample.cram" },
      checkedOptions: {},
      configValues: {},
      rowValues: {},
      bundleRootPath: wgsExtractBundleRoot,
    }),
    false,
  );
  const repairBamAction = bundle.manifest.pages
    .find((page) => page.id === "extract")
    .sections.find((section) => section.id === "bam-commands")
    .actions.find((action) => action.id === "repair-ftdna-bam");
  assert.equal(repairBamAction.command.executable, "{{bundleRoot}}/scripts/run-wgsextract.sh");
  assert.deepEqual(repairBamAction.command.arguments, ["reads", "repair", "--input", "{{bam_path}}"]);
  assert.deepEqual(repairBamAction.command.optionalArguments[0], ["--outdir", "{{out_dir}}"]);

  const annotate = bundle.manifest.pages
    .find((page) => page.id === "vcf")
    .sections.find((section) => section.id === "vcf-annotation");
  assert.equal(annotate.dataSource.path, "scripts/run-wgsextract.sh");
  assert.deepEqual(annotate.dataSource.arguments, ["ref", "status", "--values"]);
  assert.deepEqual(annotate.dataSource.optionalArguments.slice(2), [["--annotation-vcf", "{{vcf_ann_vcf}}"], ["--input", "{{vcf_path}}"]]);
  const annotateAction = annotate.actions.find((action) => action.id === "vcf-annotate");
  const spliceaiAction = annotate.actions.find((action) => action.id === "vcf-spliceai");
  const alphamissenseAction = annotate.actions.find((action) => action.id === "vcf-alphamissense");
  const pharmgkbAction = annotate.actions.find((action) => action.id === "vcf-pharmgkb");
  assert.ok(annotateAction, "VCF annotate action exists");
  assert.equal(annotateAction.command.arguments.includes("--ann-vcf"), false);
  assert.deepEqual(annotateAction.command.optionalArguments[0], ["--ann-vcf", "{{library.annotationVcfArgument}}"]);
  assert.deepEqual(
    missingPlaceholders(annotateAction.command, {
      fieldValues: { vcf_path: "input.vcf.gz" },
      checkedOptions: {},
      configValues: {},
      rowValues: {},
      bundleRootPath: wgsExtractBundleRoot,
    }),
    [],
  );
  assert.equal(
    conditionMatches(annotateAction.disabledWhen[0], {
      fieldValues: { "library.annotationVcfReady": "false" },
      checkedOptions: {},
      configValues: {},
      rowValues: {},
      bundleRootPath: wgsExtractBundleRoot,
    }),
    true,
  );
  assert.equal(
    conditionMatches(annotateAction.disabledWhen[0], {
      fieldValues: { "library.annotationVcfReady": "true" },
      checkedOptions: {},
      configValues: {},
      rowValues: {},
      bundleRootPath: wgsExtractBundleRoot,
    }),
    false,
  );
  assert.match(
    displayCommand(annotateAction.command, {
      fieldValues: { vcf_path: "input.vcf.gz", "library.annotationVcfArgument": "annotation.vcf.gz" },
      checkedOptions: {},
      configValues: {},
      rowValues: {},
      bundleRootPath: wgsExtractBundleRoot,
    }),
    /--ann-vcf annotation\.vcf\.gz/,
  );
  assert.deepEqual(spliceaiAction.command.optionalArguments[0], ["--spliceai-file", "{{library.spliceaiFile}}"]);
  assert.deepEqual(alphamissenseAction.command.optionalArguments[0], ["--am-file", "{{library.alphamissenseFile}}"]);
  assert.deepEqual(pharmgkbAction.command.optionalArguments[0], ["--pharmgkb-file", "{{library.pharmgkbFile}}"]);
  const repairVcfAction = bundle.manifest.pages
    .find((page) => page.id === "extract-vcf")
    .sections.find((section) => section.id === "vcf-management")
    .actions.find((action) => action.id === "vcf-repair-ftdna");
  assert.equal(repairVcfAction.command.executable, "{{bundleRoot}}/scripts/run-wgsextract.sh");
  assert.deepEqual(repairVcfAction.command.arguments, ["vcf", "repair", "--source", "ftdna", "--input", "{{vcf_path}}"]);
  assert.deepEqual(repairVcfAction.command.optionalArguments[0], ["--outdir", "{{out_dir}}"]);

  const vcfInfo = bundle.manifest.pages
    .find((page) => page.id === "vcf")
    .sections.find((section) => section.id === "vcf-info-commands");
  assert.ok(vcfInfo, "VCF page includes the Info Commands section");
  assert.deepEqual(
    vcfInfo.actions.map((action) => action.id),
    ["vcf-basic-info", "vcf-qc", "view-vcf", "vcf-variantqc", "vcf-granite-qc"],
  );
  assert.deepEqual(vcfInfo.actions[0].command.arguments, ["inspect", "--input", "{{vcf_path}}"]);
  assert.deepEqual(vcfInfo.actions[1].command.arguments, ["qc", "vcf", "--vcf-input", "{{vcf_path}}"]);
  assert.equal(vcfInfo.actions[2].viewerInput, "vcf_path");
  assert.deepEqual(vcfInfo.actions[2].prerequisiteArguments, ["consensus", "apply", "--vcf-input", "{{vcf_path}}"]);
  assert.deepEqual(vcfInfo.actions[3].command.arguments, ["qc", "vcf", "--engine", "variantqc", "--vcf-input", "{{vcf_path}}"]);
  assert.deepEqual(vcfInfo.actions[3].openOutput, ["variantqc_report"]);
  assert.equal(vcfInfo.actions[3].resultCard, undefined);
  assert.deepEqual(vcfInfo.actions[4].command.arguments, ["qc", "vcf", "--engine", "granite", "--vcf-input", "{{vcf_path}}"]);

  const vcfPage = bundle.manifest.pages.find((page) => page.id === "vcf");
  const vcfPathControl = vcfPage.sections
    .find((section) => section.id === "vcf-inputs")
    .controls.find((control) => control.id === "vcf_path");
  assert.equal(vcfPathControl.multiple, true, "VCF Input allows multi-file selection");

  const multiVcfContext = commandContextFromState({
    manifest: bundle.manifest,
    fieldValues: { vcf_path: "/data/first.vcf.gz\n/data/second.vcf.gz\n/data/third.vcf.gz", body: "line1\nline2" },
    checkedOptions: {},
    configValues: {},
    bundleRootPath: wgsExtractBundleRoot,
  });
  const basicCmd = displayCommand(vcfInfo.actions[0].command, multiVcfContext);
  assert.match(basicCmd, / inspect --input \/data\/first\.vcf\.gz$/);
  const graniteCmd = displayCommand(vcfInfo.actions[4].command, multiVcfContext);
  assert.match(graniteCmd, /qc vcf --engine granite --vcf-input \/data\/first\.vcf\.gz$/);
  const variantqcCmd = displayCommand(vcfInfo.actions[3].command, multiVcfContext);
  assert.match(
    variantqcCmd,
    /qc vcf --engine variantqc --vcf-input \/data\/first\.vcf\.gz --extra-vcf \/data\/second\.vcf\.gz --extra-vcf \/data\/third\.vcf\.gz$/,
  );
  const singleVcfCmd = displayCommand(vcfInfo.actions[3].command, {
    ...multiVcfContext,
    fieldValues: { vcf_path: "/data/only.vcf.gz" },
  });
  assert.match(singleVcfCmd, /qc vcf --engine variantqc --vcf-input \/data\/only\.vcf\.gz$/);
  const multilineTextCmd = displayCommand(
    { executable: "curl", arguments: ["--data", "{{body}}"] },
    multiVcfContext,
  );
  assert.equal(multilineTextCmd, "curl --data 'line1\nline2'");
});

test("WGSExtract DNA-test files links to RAW tools and owns the #1107 consumer formats (#1984)", async () => {
  const bundle = await loadReadOnlyWgsExtractBundle();
  const extract = bundle.manifest.pages.find((page) => page.id === "extract");
  const microarray = bundle.manifest.pages.find((page) => page.id === "dna-test-files");
  assert.equal(microarray.title, "Microarray RAW");
  assert.ok(extract.sections.some((section) => section.pageLink === microarray.id));
  // Owner request: a RAW file already in hand opens RAW: Analyze & Report, not Extract & Transform.
  assert.ok(microarray.sections.some((section) => section.pageLink === "raw"));
  for (const id of ["microarray-formats", "microarray-refinements"]) {
    assert.deepEqual(bundle.manifest.pages.filter((page) => page.sections.some((section) => section.id === id)).map((page) => page.id), [microarray.id]);
  }
  const formats = microarray.sections
    .flatMap((section) => section.controls ?? [])
    .find((control) => control.id === "microarray_formats");
  assert.ok(formats, "microarray_formats control exists");

  const byId = new Map(formats.options.map((option) => [option.id, option]));
  assert.equal(byId.get("combined_v3")?.title, "v3");
  assert.equal(byId.get("combined_v3")?.group, "Combined");
  assert.match(byId.get("combined_v3")?.groupTooltip ?? "", /CombinedKit v3.*CombinedKit v5 expands v3/);
  assert.equal(byId.get("all")?.title, "v5");
  assert.equal(byId.get("all")?.group, "Combined");
  assert.equal(byId.get("all")?.selected, true);

  const v5Formats = [
    "23andme_v2", "ancestry_v2ab", "ancestry_v2cd", "ancestry_v2e",
    "ftdna_v1_affy", "ftdna_v4", "ftdna_v2y", "ftdna_v3y", "ftdna_v4y",
    "myheritage_v3", "tellmegen", "genera", "mthfr",
    "meudna_v1", "meudna_v2", "selfdecode", "nucleus",
  ];
  for (const id of v5Formats) {
    assert.ok(byId.has(id), `missing CombinedKit v5 format option: ${id}`);
    assert.notEqual(byId.get(id)?.advancedOnly, true, `${id} should be visible in Basic mode`);
  }
  // 23andMe v2 sits first on the 23andMe row; FTDNA v1 (Affy) sits first on
  // the FamilyTreeDNA row; FTDNA Y files sit on their own Build 38 row.
  const idsInGroup = (group) => formats.options.filter((o) => o.group === group).map((o) => o.id);
  assert.deepEqual(idsInGroup("23andMe"), [
    "23andme_v2", "23andme_v3", "23andme_v4", "23andme_v5", "23andme_v35", "23andme_api",
  ]);
  assert.equal(byId.get("23andme_v2")?.title, "v2");
  assert.deepEqual(idsInGroup("AncestryDNA"), [
    "ancestry_v1", "ancestry_v2ab", "ancestry_v2cd", "ancestry_v2e",
  ]);
  assert.deepEqual(idsInGroup("FamilyTreeDNA"), [
    "ftdna_v1_affy", "ftdna_v2", "ftdna_v3", "ftdna_v4",
  ]);
  assert.deepEqual(idsInGroup("FTDNA (Y only)"), [
    "ftdna_v2y", "ftdna_v3y", "ftdna_v4y",
  ]);
  // Formats not in Build 37 carry their build's footnote, derived from CLI formats.py.
  const cliFormats = await readFile(path.join(repoRoot, "../src/wgsextract_cli/core/microarray/formats.py"), "utf8");
  const buildFootnote = { NCBI36: "build36", GRCh38: "build38" };
  const templateBuilds = new Map(
    [...cliFormats.matchAll(/"([^"]+)":\s*\{[^}]*"build":\s*"(NCBI36|GRCh38)"/g)].map(([, name, build]) => [name, buildFootnote[build]]),
  );
  const aliasSection = cliFormats.match(/FORMAT_ALIASES\s*=\s*\{([\s\S]*?)\n\}/)?.[1] ?? "";
  const aliases = new Map([...aliasSection.matchAll(/"([^"]+)":\s*"([^"]+)"/g)].map(([, alias, target]) => [alias, target]));
  assert.ok(templateBuilds.size > 0 && aliases.size > 0, "failed to parse CLI microarray formats.py");
  const expectedFootnotes = Object.fromEntries(
    formats.options.flatMap((option) => {
      const footnote = templateBuilds.get(aliases.get(option.id) ?? "");
      return footnote ? [[option.id, footnote]] : [];
    }),
  );
  const footnoted = Object.fromEntries(formats.options.filter((option) => option.footnote).map((option) => [option.id, option.footnote]));
  assert.deepEqual(footnoted, expectedFootnotes);
  assert.equal(footnoted["23andme_v2"], "build36");
  assert.equal(footnoted.selfdecode, "build38");
  assert.deepEqual(idsInGroup("MyHeritage"), [
    "myheritage_v1", "myheritage_v2", "myheritage_v3",
  ]);
  for (const dropped of [
    "23andme_v5_2025", "ancestry_v2", "ancestry_v2_2021", "ancestry_v2_2024",
    "myheritage_gsa_2025", "myheritage_gsa_2025_609424",
  ]) {
    assert.ok(!byId.has(dropped), `dropped format should not appear in GUI: ${dropped}`);
  }
});

test("manifest-fixture TOML cache reloads a same-size, same-timestamp edit", async (t) => {
  const bundleRoot = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-toml-cache-"));
  t.after(() => rm(bundleRoot, { recursive: true, force: true }));
  const stringsDir = path.join(bundleRoot, "strings");
  await mkdir(stringsDir, { recursive: true });
  await writeFile(path.join(bundleRoot, "manifest.json"), JSON.stringify({
    id: "toml-cache-regression",
    displayName: "bundle.title",
    summary: "Fixture",
    pages: [],
  }));
  const fixed = new Date("2025-01-01T00:00:00Z");
  const stringsFile = path.join(stringsDir, "strings.en.toml");
  await writeFile(stringsFile, '"bundle.title" = "Old"\n', "utf8");
  await utimes(stringsFile, fixed, fixed);
  const beforeStat = await stat(stringsFile);

  const first = await loadLocalizedBundle("en", repoRoot, bundleRoot);
  assert.equal(first.manifest.displayName, "Old");

  await writeFile(stringsFile, '"bundle.title" = "New"\n', "utf8");
  await utimes(stringsFile, fixed, fixed);
  const afterStat = await stat(stringsFile);
  assert.equal(afterStat.size, beforeStat.size);
  assert.equal(afterStat.mtimeMs, beforeStat.mtimeMs);

  const second = await loadLocalizedBundle("en", repoRoot, bundleRoot);
  assert.equal(second.manifest.displayName, "New");
});
