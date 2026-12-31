import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { commandContextFromState, placeholdersIn } from "../dist/shared/rendering.js";
import { localizeManifest, parseTomlStrings } from "../dist/shared/localization.js";
import { actionTitledForUIMode, basicCommandPrefixes, basicModeHiddenInputs, commandPrefix, commandRunBy, visibleActions, visibleControls, visibleOptions, visiblePages, visibleSections } from "../dist/shared/ui-mode.js";

const appRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const wgsExtract = path.resolve(appRoot, "..", "examples", "WGSExtract");

function expandIncludes(page) {
  if (!Array.isArray(page.sections)) return page;
  const sections = [];
  for (const item of page.sections) {
    if (item && typeof item === "object" && typeof item.sectionInclude === "string") {
      let raw = readFileSync(path.join(wgsExtract, "sections", item.sectionInclude), "utf8");
      for (const [k, v] of Object.entries(item.includeParams ?? {})) {
        raw = raw.replaceAll(`{{@${k}}}`, String(v));
      }
      const parsed = JSON.parse(raw);
      const list = Array.isArray(parsed) ? parsed : [parsed];
      if (Array.isArray(item.parentControls) && item.parentControls.length && list[0]) {
        list[0].controls = [...(list[0].controls ?? []), ...item.parentControls];
      }
      sections.push(...list);
    } else {
      sections.push(item);
    }
  }
  return { ...page, sections };
}

function wgsExtractManifest() {
  const manifest = JSON.parse(readFileSync(path.join(wgsExtract, "manifest.json"), "utf8").replace(/^\s*\/\/.*$/gm, ""));
  return { ...manifest, pages: manifest.pages.map((name) => expandIncludes(JSON.parse(readFileSync(path.join(wgsExtract, "pages", name), "utf8")))) };
}

const sample = {
  pages: [
    {
      id: "common",
      title: "Common",
      sections: [
        {
          id: "inputs",
          controls: [
            { id: "input", kind: "path" },
            { id: "region", kind: "text", advancedOnly: true },
            { id: "library", kind: "path", advancedOnly: true },
            { id: "flags", kind: "checkboxGroup", advancedOnly: true, options: [{ id: "--on", selected: true }, { id: "--extra" }] },
            {
              id: "formats",
              kind: "checkboxGroup",
              options: [{ id: "v3", selected: true }, { id: "v5" }, { id: "long", advancedOnly: true }],
            },
          ],
          actions: [{ id: "run", command: { executable: "tool", arguments: ["{{input}}"] } }],
        },
        { id: "tuning", controls: [{ id: "depth", kind: "text", advancedOnly: true }] },
        { id: "expert", advancedOnly: true, controls: [{ id: "expert_only", kind: "text" }] },
      ],
    },
    { id: "hidden", title: "Hidden", advancedOnly: true, sections: [{ id: "s", controls: [{ id: "x", kind: "text" }] }] },
    { id: "emptied", title: "Emptied", sections: [{ id: "s", actions: [{ id: "a", advancedOnly: true, command: { executable: "tool" } }] }] },
  ],
};

test("an action's command words run from its first word to its first option, or stay open at a placeholder", () => {
  assert.deepEqual(commandPrefix(["--json", "tools", "list"]), { words: ["tools", "list"], open: false });
  assert.deepEqual(commandPrefix(["qc", "vcf", "--engine", "variantqc", "--vcf", "{{input}}"]), { words: ["qc", "vcf"], open: false });
  assert.deepEqual(commandPrefix(["vcf", "{{caller}}", "--ref"]), { words: ["vcf"], open: true });

  const prefixes = [commandPrefix(["qc", "vcf", "--engine", "variantqc", "--vcf", "x"]), commandPrefix(["health", "{{kind}}"])];
  assert.ok(commandRunBy("qc vcf", prefixes));
  assert.ok(commandRunBy("qc", prefixes));
  assert.ok(commandRunBy("health cyp2d6", prefixes));
  assert.ok(!commandRunBy("call phase", prefixes));
});

test("WGS Extract's Basic mode runs VariantQC but not DeepVariant, and the Tools list's own buttons don't count", () => {
  const manifest = wgsExtractManifest();
  const tools = manifest.pages.find((page) => page.id === "tools").sections[0].controls[0];
  const prefixes = basicCommandPrefixes(manifest, tools);

  assert.ok(commandRunBy("qc vcf", prefixes));
  assert.ok(!commandRunBy("call small", prefixes));
  assert.ok(!commandRunBy("tools get", prefixes));
  assert.ok(commandRunBy("tools get", basicCommandPrefixes(manifest)));
});

test("Basic hides advancedOnly pages, sections, controls and options, and pages or sections it leaves empty", () => {
  assert.deepEqual(visiblePages(sample, "basic").map((page) => page.id), ["common"]);
  assert.deepEqual(visiblePages(sample, "advanced").map((page) => page.id), ["common", "hidden", "emptied"]);

  const [page] = sample.pages;
  assert.deepEqual(visibleSections(page, "basic").map((section) => section.id), ["inputs"]);
  assert.deepEqual(visibleSections(page, "advanced").map((section) => section.id), ["inputs", "tuning", "expert"]);

  const [inputs] = page.sections;
  assert.deepEqual(visibleControls(inputs, "basic").map((control) => control.id), ["input", "formats"]);
  assert.deepEqual(visibleOptions(inputs.controls[4].options, "basic").map((option) => option.id), ["v3", "v5"]);
  assert.equal(visibleOptions(inputs.controls[4].options, "advanced").length, 3);
});

test("WGS Extract's variant-calling matrix offers Basic only bcftools SNPs and InDels", () => {
  const strings = parseTomlStrings(readFileSync(path.join(wgsExtract, "strings", "strings.en.toml"), "utf8"));
  const section = localizeManifest(wgsExtractManifest(), strings).pages
    .find((page) => page.id === "extract")
    .sections.find((item) => item.id === "variant-calling");
  const matrix = section.controls.find((control) => control.kind === "checkboxMatrix");
  const rows = (mode) => visibleControls(section, mode).filter((control) => matrix.matrixRows.includes(control.id));
  assert.deepEqual(rows("basic").map((row) => row.label), ["BCFTools"]);
  assert.deepEqual(visibleOptions(rows("basic")[0].options, "basic").map((option) => option.id), ["snp", "indel"]);
  assert.deepEqual(visibleActions(section.actions, "basic").map((action) => action.id), ["vcf-call"]);
  // Advanced adds a row per other caller, each with its own button.
  assert.deepEqual(rows("advanced").map((row) => row.action), [
    "vcf-call", "vcf-freebayes", "vcf-gatk", "vcf-deepvariant", "vcf-clair3", "vcf-call-delly", "vcf-call-sniffles", "vcf-call-pbsv",
  ]);
});

test("an action without an advancedTitle keeps its title in Advanced", () => {
  const actions = [{ id: "run", title: "Run", command: { executable: "tool" } }];
  assert.equal(visibleActions(actions, "advanced")[0].title, "Run");
});

test("a row action shows its advancedTitle in Advanced and its title in Basic", () => {
  const action = { id: "delete", title: "Delete", advancedTitle: "Delete files", command: { executable: "tool" } };
  assert.equal(actionTitledForUIMode(action, "basic").title, "Delete");
  assert.equal(actionTitledForUIMode(action, "advanced").title, "Delete files");
});

test("Basic runs commands with hidden settings at their defaults and hidden options unchecked, keeping hidden paths", () => {
  const state = {
    manifest: sample,
    fieldValues: { input: "/data/sample.bam", region: "chrY", library: "/refs", depth: "30" },
    checkedOptions: { flags: new Set(["--extra"]), formats: new Set(["v5", "long"]) },
  };

  const basic = commandContextFromState({ ...state, uiMode: "basic" });
  assert.equal(basic.fieldValues.input, "/data/sample.bam");
  assert.equal(basic.fieldValues.region, "");
  assert.equal(basic.fieldValues.depth, "");
  assert.equal(basic.fieldValues.library, "/refs");
  assert.equal(basic.checkedOptions.flags, "--on");
  assert.equal(basic.checkedOptions.formats, "v5");

  const advanced = commandContextFromState({ ...state, uiMode: "advanced" });
  assert.equal(advanced.fieldValues.region, "chrY");
  assert.equal(advanced.checkedOptions.flags, "--extra");
  assert.equal(advanced.checkedOptions.formats, "long,v5");
  // The saved values themselves are untouched.
  assert.deepEqual([...state.checkedOptions.formats], ["v5", "long"]);
});

test("a control Basic shows anywhere keeps its value in Basic", () => {
  const manifest = {
    pages: [
      { id: "a", sections: [{ id: "s", controls: [{ id: "shared", kind: "text", advancedOnly: true }] }] },
      { id: "b", sections: [{ id: "s", controls: [{ id: "shared", kind: "text" }] }] },
    ],
  };
  assert.equal(basicModeHiddenInputs(manifest).controls.has("shared"), false);
});

test("every WGS Extract action shown in Basic can get its required inputs in Basic", () => {
  const manifest = wgsExtractManifest();
  const controls = new Map();
  for (const page of manifest.pages) {
    for (const section of page.sections ?? []) {
      for (const control of section.controls ?? []) {
        controls.set(control.id, control);
      }
    }
  }
  const problems = [];
  for (const page of visiblePages(manifest, "basic")) {
    const shownOnPage = new Set(visibleSections(page, "basic").flatMap((section) => visibleControls(section, "basic").map((control) => control.id)));
    for (const section of visibleSections(page, "basic")) {
      for (const action of (section.actions ?? []).filter((candidate) => candidate.advancedOnly !== true)) {
        for (const placeholder of placeholdersIn(action.command?.arguments ?? [])) {
          const control = controls.get(placeholder);
          // Paths (the Reference Library) keep their value when hidden; anything else must be on the page to be set.
          if (control && control.kind !== "path" && !shownOnPage.has(placeholder) && !control.value) {
            problems.push(`${page.id}/${action.id} needs ${placeholder}`);
          }
        }
      }
    }
  }
  assert.deepEqual(problems, []);
});

test("WGS Extract starts Basic with the common pages and keeps the expert ones for Advanced", () => {
  const manifest = wgsExtractManifest();
  const basicPages = visiblePages(manifest, "basic").map((page) => page.id);
  assert.ok(!basicPages.includes("workflows"));
  // Owner's reorganization: Info and Extract & Transform pages for FASTQ, BAM/CRAM, VCF and RAW all show in Basic.
  for (const id of ["datasets", "fastq", "info-bam", "vcf", "raw", "extract-fastq", "extract", "extract-vcf", "extract-raw", "library", "reference-genomes", "settings"]) {
    assert.ok(basicPages.includes(id), id);
  }
  assert.deepEqual(
    visibleSections(manifest.pages.find((page) => page.id === "extract-raw"), "basic").map((s) => s.id),
    ["raw-inputs", "raw-merge"],
  );
  // Generate cFASTA is a Basic task (its region and quality options stay Advanced); cFASTA to gVCF on RAW is Advanced.
  assert.ok(basicPages.includes("cfasta"));
  assert.ok(visiblePages(manifest, "advanced").some((page) => page.id === "cfasta"));
  const extractRaw = manifest.pages.find((p) => p.id === "extract-raw");
  assert.ok(!visibleSections(extractRaw, "basic").some((s) => s.id === "consensus-fasta"));
  assert.ok(visibleSections(extractRaw, "advanced").some((s) => s.id === "consensus-fasta"));
  for (const pageId of ["info-bam", "extract", "vcf", "extract-vcf"]) {
    const page = manifest.pages.find((p) => p.id === pageId);
    const ids = (page.sections ?? []).flatMap((s) => (s.controls ?? []).map((c) => c.id));
    assert.ok(!ids.includes("ref_path"), `${pageId} omits Reference Data Library selector`);
  }
  assert.equal(visiblePages(manifest, "advanced").length, manifest.pages.length);
});

test("WGS Extract's Basic mode offers Unmapped beside the region buttons, Detailed WES Coverage and yFull", () => {
  const manifest = wgsExtractManifest();
  const page = (id) => manifest.pages.find((p) => p.id === id);
  const section = (pageId, id) => page(pageId).sections.find((s) => s.id === id);
  assert.deepEqual(visibleActions(section("extract", "extract-inputs").actions, "basic").map((a) => a.id),
    ["region-mt", "region-y", "region-ymt", "unmapped"]);
  // BAM Subset and its WES Regions checkbox stay in Advanced's second half of the pane.
  const more = section("extract", "extract-more");
  assert.equal(more.advancedOnly, true);
  assert.ok(more.controls.some((control) => control.id === "extract_wes"));
  assert.ok(!more.actions.some((action) => action.id === "unmapped"));
  assert.ok(visibleActions(section("info-bam", "coverage").actions, "basic").some((a) => a.id === "detailed-wes-coverage"));
  assert.ok(visiblePages(manifest, "basic").some((p) => p.id === "origins"));
  assert.deepEqual(visibleActions(section("origins", "yfull-bam").actions, "basic").map((a) => a.id), ["yfull-generate"]);
});

test("the CLI features added for Advanced mode stay out of Basic", () => {
  const manifest = wgsExtractManifest();
  // Analyze: RAW's chip identification and detailed info were promoted to Basic by the owner's reorganization, To Unaligned BAM
  // joined Realign/Unalign BAM/CRAM in Basic, the owner put Change RAW File Build above Merge in Basic's Extract: RAW, and
  // Generate cFASTA became its own Basic task.
  const promoted = new Set([
    "raw/chip_file",
    "raw/info-chip",
    "raw/info-chip-detailed",
    "raw/info-chip-list",
    "raw/chip_compare_file1",
    "raw/chip_compare_file2",
    "raw/microarray-compare",
    // cFASTA inspection and comparison join microarray inspection and comparison in Basic Analyze.
    "raw/cfasta_info_file",
    "raw/raw-info",
    "raw/raw-info-detailed",
    "raw/cfasta_compare_file1",
    "raw/cfasta_compare_file2",
    "raw/raw-compare",
    "extract-raw/raw_liftover_file",
    "extract-raw/raw_liftover_target",
    "extract-raw/microarray-liftover",
    "extract-raw/raw_merge_files",
    "extract-raw/raw_merge_conflict",
    "extract-raw/raw_merge_formats",
    "extract-raw/raw_merge_output",
    "extract-raw/microarray-merge",
    "extract/bam-to-ubam",
    "cfasta/generate-cfa",
    "raw/compare_file1",
    "raw/compare_file2",
    "raw/haplogrep_tree",
    "raw/compare-files",
    // Origins (Ancestral Roots + Haplogroups) reads a microarray or cFASTA file and selects mito trees in Basic mode.
    "origins/chip_file",
    "origins/cfasta_path",
    "origins/cfasta_info_file",
    "origins/haplogrep_tree",
    // PGS and Extract: RAW read microarray and cFASTA files in Basic mode.
    "pgs/chip_file",
    "pgs/cfasta_info_file",
    "impute/chip_file",
    "extract-raw/chip_file",
    "extract-raw/cfasta_info_file",
    // Owner request: Y Tree and Mito tree selectors are available in Basic mode.
    "info-bam/haplogrep_tree",
    // Owner request: core VCF annotations (VEP, ClinVar, gnomAD) and Chain are available in Basic mode.
    "extract-vcf/chain_annotations_basic",
    "extract-vcf/vcf-clinvar",
    "extract-vcf/vcf-gnomad",
    "extract-vcf/vcf-chain-annotate-basic",
  ]);
  const leaks = [];
  for (const page of visiblePages(manifest, "basic")) {
    for (const section of visibleSections(page, "basic")) {
      for (const control of visibleControls(section, "basic")) {
        if (String(control.label).startsWith("controls.cli.")) leaks.push(`${page.id}/${control.id}`);
      }
      for (const action of section.actions ?? []) {
        if (action.advancedOnly !== true && String(action.title).startsWith("actions.cli.")) leaks.push(`${page.id}/${action.id}`);
      }
    }
  }
  assert.deepEqual(leaks.filter((leak) => !promoted.has(leak)), []);
  const originsPage = manifest.pages.find((page) => page.id === "origins");
  const haplogroupSection = originsPage.sections.find((sec) => sec.id === "haplogroup-analysis");
  const mtdnaSection = originsPage.sections.find((sec) => sec.id === "haplogroup-analysis-mt");
  const basicYIds = visibleControls(haplogroupSection, "basic").map((control) => control.id);
  const basicMtIds = visibleControls(mtdnaSection, "basic").map((control) => control.id);
  assert.ok(basicYIds.includes("yleaf_tree"), "Y Tree is visible in Basic mode");
  assert.ok(basicMtIds.includes("haplogrep_tree"), "Mito tree is visible in Basic mode");
  const workflows = manifest.pages.find((page) => page.id === "workflows");
  assert.equal(workflows.advancedOnly, true);
  assert.ok(visiblePages(manifest, "advanced").some((page) => page.id === "workflows"));
});

test("every WGS Extract list with a row template fills each of its columns", () => {
  const missing = [];
  for (const page of wgsExtractManifest().pages) {
    for (const section of page.sections ?? []) {
      for (const control of section.controls ?? []) {
        const values = control.rowTemplate?.values;
        if (!values) continue;
        for (const column of control.columns ?? []) {
          if (!["name", "status"].includes(column.id) && !(column.id in values)) missing.push(`${page.id}/${control.id}/${column.id}`);
        }
      }
    }
  }
  assert.deepEqual(missing, []);
});

test("WGS Extract asks before an Example Datasets download over 25 GB", async () => {
  const { isActionVisible } = await import("../dist/shared/rendering-conditions.js");
  const datasets = wgsExtractManifest().pages.find((page) => page.id === "datasets");
  const actions = datasets.sections.find((section) => section.id === "example-datasets").actions
    .filter((action) => action.command?.arguments?.includes("get"));
  const shown = (example_all, example_tag) => actions.filter((action) => isActionVisible(action, {
    fieldValues: { example_tag }, checkedOptions: { example_all },
  }));
  for (const [all, tag, id, confirms] of [
    ["", "", "example-download-starter", false],
    ["", "smallest", "example-download", false],
    ["--all", "", "example-download-all", true],
    ["", "pacbio", "example-download-large-tag", true],
  ]) {
    const visible = shown(all, tag);
    assert.deepEqual(visible.map((action) => action.id), [id], `${all} ${tag}`);
    assert.equal(Boolean(visible[0].confirm), confirms, `${all} ${tag}`);
  }
});

test("Extract: FASTQ's FASTQ Management offers Merge and Split in Basic, merging lanes by default", () => {
  const page = wgsExtractManifest().pages.find((candidate) => candidate.id === "extract-fastq");
  const sections = visibleSections(page, "basic");
  assert.deepEqual(sections.slice(0, 2).map((section) => section.id), ["fastq-inputs", "fastq-management"]);
  const management = sections[1];
  assert.deepEqual(visibleActions(management.actions, "basic").map((action) => action.command.arguments.slice(0, 2)), [
    ["reads", "merge"],
    ["reads", "split"],
  ]);
  const flags = Object.fromEntries(visibleControls(management, "basic").map((control) => [control.options[0].id, Boolean(control.options[0].selected)]));
  assert.deepEqual(flags, {
    "--merge-lanes": true,
    "--interleave": false,
    "--merge-runs": false,
    "--split-pairs": false,
    "--split-lanes": false,
    "--split-runs": false,
  });
});
