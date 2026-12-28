import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import {
  checkedOptionsForContext, commandContextFromState, disabledReason, hydrateRows, initialCheckedOptions, initialFieldValues,
  missingPlaceholders, multiPathControlsFromManifest, optionDisabledReason, parseFlatToml, renderedCommand, withoutDisabledOptions,
} from "../dist/shared/rendering.js";

test("parses flat TOML inline comments outside quoted strings", () => {
  assert.deepEqual({ ...parseFlatToml('plain = value # comment\nquoted = "value # not comment" # comment\n') }, {
    plain: "value",
    quoted: "value # not comment",
  });
});

test("hydrates whitespace-only row metadata as empty", () => {
  const rows = hydrateRows({ rowTemplate: { id: "one", title: "One", status: "   " }, items: [{}] });

  assert.equal(rows[0].status, undefined);
});

function expandPageIncludes(page) {
  if (!Array.isArray(page.sections)) return page;
  const sections = [];
  for (const item of page.sections) {
    if (item && typeof item === "object" && typeof item.sectionInclude === "string") {
      let raw = readFileSync(new URL(`../../examples/WGSExtract/sections/${item.sectionInclude}`, import.meta.url), "utf8");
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

const wgsPages = ["fastq", "info-bam", "vcf", "raw", "extract-fastq", "extract", "dna-test-files", "origins", "extract-vcf", "extract-raw", "workflows", "settings", "library", "datasets"]
  .map((id) => expandPageIncludes(JSON.parse(readFileSync(new URL(`../../examples/WGSExtract/pages/${id}.json`, import.meta.url), "utf8"))));
const wgsManifest = { pages: wgsPages };

function wgsAction(pageID, actionID) {
  const page = wgsPages.find((item) => item.id === pageID);
  return page.sections.flatMap((section) => section.actions ?? []).find((item) => item.id === actionID);
}

function wgsContext(fieldValues = {}, checkedOptions = {}) {
  return {
    bundleRootPath: "bundle",
    multiPathControls: multiPathControlsFromManifest(wgsManifest),
    fieldValues: { ...initialFieldValues(wgsManifest), bam_path: "sample.bam", ref_fasta: "ref.fa", ...fieldValues },
    checkedOptions: checkedOptionsForContext({ ...initialCheckedOptions(wgsManifest), ...checkedOptions }),
  };
}

function wgsCommand(pageID, actionID, fieldValues = {}, checkedOptions = {}) {
  return renderedCommand(wgsAction(pageID, actionID).command, wgsContext(fieldValues, checkedOptions)).arguments;
}

test("WGSExtract new options do not change default argv or selected formats", () => {
  // contract: moving microarray export (#1984) preserves the default BAM invocation.
  assert.deepEqual(wgsCommand("dna-test-files", "microarray-generate"), [
    "microarray", "make", "--input", "sample.bam", "--formats", "23andme_v35,23andme_v5,all",
  ]);
  for (const [page, action, flag] of [
    ["extract", "region-y", "--poz"], ["extract", "region-y", "--ybrowse"],
    ["extract", "vcf-gatk", "--scatter"],
    ["extract", "realign", "--keep-fastq"],
    ["fastq", "multiqc", "--force"],
  ]) {
    assert.ok(!wgsCommand(page, action).includes(flag));
  }
});

test("#1984 DNA-test files uses the selected shared input without falling back to an old selection", () => {
  const action = wgsAction("dna-test-files", "microarray-generate");
  const fields = { bam_path: "sample.cram.crai", vcf_path: "my sample.vcf.gz\nsecond.vcf.gz" };
  assert.ok(disabledReason(action, wgsContext(fields)), "BAM/CRAM indexes are not data files");

  const fromVCF = { ...fields, microarray_input_source: "vcf_path", microarray_sample: "Person1" };
  const context = wgsContext(fromVCF);
  assert.equal(disabledReason(action, context), undefined, "an unused BAM/CRAM index does not block VCF export");
  // contract: the CLI takes exactly one input, with spaces preserved.
  assert.deepEqual(renderedCommand(action.command, context).arguments, [
    "microarray", "make", "--input", "my sample.vcf.gz", "--formats", "23andme_v35,23andme_v5,all", "--sample", "Person1",
  ]);
  // contract: BAM paths are literal and the CLI rejects the VCF-only --sample flag for BAM/CRAM.
  assert.deepEqual(renderedCommand(action.command, wgsContext({
    ...fromVCF, microarray_input_source: "bam_path", bam_path: "sample.bam ",
  })).arguments, ["microarray", "make", "--input", "sample.bam ", "--formats", "23andme_v35,23andme_v5,all"]);
  assert.deepEqual(missingPlaceholders(action.command, wgsContext({
    ...fromVCF, bam_path: "previous.bam", vcf_path: "",
  })), ["vcf_path"]);
});

test("WGSExtract variant calling: each matrix row runs its own caller, with gVCF and Merged per run", () => {
  // bcftools: SNP and InDel checked, one file per type, and no gVCF even if config.toml asks for one.
  assert.deepEqual(wgsCommand("extract", "vcf-call"), [
    "call", "all", "--input", "sample.bam", "--types", "indel,snp", "--reference-evidence=none",
  ]);
  const both = { vcf_merge: ["--merge"], vcf_gvcf: ["--reference-evidence=gvcf"] };
  const bcftools = wgsCommand("extract", "vcf-call", {}, { vcf_call_types: ["snp"], ...both });
  assert.deepEqual(bcftools.slice(4, 6), ["--types", "snp"]);
  assert.ok(bcftools.includes("--merge") && bcftools.includes("--reference-evidence=gvcf"), bcftools.join(" "));
  // Delly's row calls its checked types with Delly alone; Merged joins its SV and CNV VCFs.
  // contract: --sv-caller names the row's caller, so call all never picks another from the reads.
  const delly = wgsCommand("extract", "vcf-call-delly", {}, { vcf_types_delly: ["cnv"], ...both });
  assert.deepEqual(delly.slice(4, 8), ["--types", "cnv", "--sv-caller", "delly"]);
  assert.ok(delly.includes("--merge") && !delly.includes("--reference-evidence=gvcf"), delly.join(" "));
  for (const caller of ["sniffles", "pbsv"]) {
    assert.deepEqual(wgsCommand("extract", `vcf-call-${caller}`, {}, both).slice(4, 8), ["--types", "sv", "--sv-caller", caller]);
  }
  // The callers that find SNPs and InDels together write one VCF, so Merged has nothing to join.
  for (const action of ["vcf-freebayes", "vcf-gatk", "vcf-deepvariant", "vcf-clair3"]) {
    assert.ok(!wgsCommand("extract", action, {}, both).includes("--merge"), action);
  }
  // gVCF also reaches the callers that write one; FreeBayes has none.
  const gvcf = { vcf_gvcf: ["--reference-evidence=gvcf"] };
  for (const action of ["vcf-call", "vcf-gatk", "vcf-deepvariant", "vcf-clair3"]) {
    // The checked box comes after the explicit none, so it wins.
    const argv = wgsCommand("extract", action, {}, gvcf);
    assert.ok(argv.indexOf("--reference-evidence=gvcf") > argv.indexOf("--reference-evidence=none"), action);
    assert.ok(wgsCommand("extract", action).includes("--reference-evidence=none"), action);
  }
  assert.ok(!wgsCommand("extract", "vcf-freebayes", {}, gvcf).includes("--reference-evidence=gvcf"));
  // One "Skip the GPU memory check" box serves both GPU callers.
  for (const action of ["vcf-gatk", "vcf-deepvariant"]) {
    assert.ok(wgsCommand("extract", action, {}, { vcf_no_gpu_check: ["--no-gpu-memory-check"] }).includes("--no-gpu-memory-check"), action);
  }
});

test("WGSExtract Header shows the BAM/CRAM header in a result card (v4's Header button)", () => {
  assert.deepEqual(wgsCommand("info-bam", "show-header"), ["inspect", "build", "--input", "sample.bam", "--header"]);
  assert.equal(wgsAction("info-bam", "show-header").resultCard, true);
});

test("WGSExtract Run Yleaf sends only native y-haplogroup flags (#538)", () => {
  assert.deepEqual(wgsCommand("info-bam", "run-yleaf"), ["lineage", "y", "--input", "sample.bam", "--tree-links", "--tree", "ftdna,isogg,theytree,yfull"]);
  assert.deepEqual(wgsCommand("info-bam", "run-yleaf", {}, {
    yleaf_tree: ["yfull", "ftdna"], yleaf_ancient: ["--ancient"], yleaf_no_ref_inference: ["--no-ref-inference"],
  }).slice(4), ["--tree-links", "--tree", "ftdna,yfull", "--ancient", "--no-ref-inference"]);
});

test("WGSExtract locked haplogrep_tree option (yfull-mtree-rcrs) is always included even when omitted from saved state", () => {
  const ctx = commandContextFromState({
    manifest: wgsManifest,
    bundleRootPath: "bundle",
    fieldValues: { ...initialFieldValues(wgsManifest), bam_path: "sample.bam" },
    checkedOptions: {
      haplogrep_tree: new Set(["mitoleaf-rcrs", "mitotree-rcrs", "phylotree-fu-rcrs", "phylotree-rcrs"]),
    },
    configValues: {},
  });
  const args = renderedCommand(wgsAction("info-bam", "run-haplogrep").command, ctx).arguments;
  const treeIdx = args.indexOf("--tree");
  assert.ok(treeIdx >= 0);
  assert.ok(args[treeIdx + 1].split(",").includes("yfull-mtree-rcrs"), args[treeIdx + 1]);
});

test("WGSExtract opt-in policies render flags and preserve manifest paths with spaces", () => {
  const args = wgsCommand("dna-test-files", "microarray-generate", {
    microarray_min_gq: "20", microarray_min_dp: "5",
    aadr_sample_id: "research_sample", aadr_sex: "U",
    indel_format: "myheritage_v3", indel_manifest: "manifests/matching chip.csv",
  }, {
    microarray_formats: ["myheritage_v3", "aadr_1240k", "aadr_ho"],
    microarray_strand_ambiguous: ["no-call"], microarray_resolve_rsids: ["--resolve-rsids"],
    microarray_absent_no_call: ["--no-assume-hom-ref"],
    microarray_exclude_filtered: ["--exclude-filtered"], microarray_call_reasons: ["--call-reasons"],
  });

  test("WGSExtract AADR 2M is a Reference Data download that unlocks the 2M format", () => {
    const page = wgsPages.find((item) => item.id === "dna-test-files");
    const section = page.sections.find((item) => item.id === "microarray-formats");
    assert.deepEqual(section.dataSource.arguments, ["ref", "status", "--values"], "the section reads library.aadrInstalled");
    const formats = section.controls.find((control) => control.id === "microarray_formats");
    const twoM = formats.options.find((option) => option.id === "aadr_2m");
    assert.ok(twoM.disabledTooltip, "a disabled 2M says why");
    const withPanel = (installed) => ({
      fieldValues: { "library.aadrInstalled": installed }, configValues: {}, rowValues: {},
      checkedOptions: { microarray_formats: "aadr_1240k,aadr_2m" },
    });
    assert.ok(optionDisabledReason(twoM, withPanel("false")), "2M is disabled without the panel");
    assert.ok(optionDisabledReason(twoM, withPanel("")), "2M is disabled until the status is known");
    assert.equal(optionDisabledReason(twoM, withPanel("true")), undefined, "2M is selectable once installed");
    assert.equal(withoutDisabledOptions(withPanel("false"), [formats]).checkedOptions.microarray_formats, "");
    assert.equal(withoutDisabledOptions(withPanel("true"), [formats]).checkedOptions.microarray_formats, "aadr_1240k,aadr_2m");
    assert.deepEqual(wgsCommand("dna-test-files", "microarray-generate", {}, {
      microarray_formats: ["aadr_2m"],
    }), [
      "microarray", "make", "--input", "sample.bam", "--formats", "aadr_2m",
    ]);
    const library = wgsPages.find((item) => item.id === "library");
    const libraryActions = library.sections.flatMap((section) => [
      ...(section.actions ?? []),
      ...(section.controls ?? []).flatMap((control) => control.rowActions ?? []),
    ]);
    const microarrayArgs = libraryActions
      .filter((action) => action.command.arguments.includes("microarray-targets"))
      .map((action) => action.command.arguments.slice(0, 3));
    assert.deepEqual(microarrayArgs, [["data", "get", "microarray-targets"], ["data", "remove", "microarray-targets"]]);
    assert.ok(!wgsCommand("dna-test-files", "microarray-generate").includes("aadr_2m"));
  });
  assert.deepEqual(args.slice(4), [
    "--formats", "aadr_1240k,aadr_ho,myheritage_v3",
    "--min-gq", "20", "--min-dp", "5", "--strand-ambiguous", "no-call",
    "--resolve-rsids", "--no-assume-hom-ref", "--exclude-filtered", "--call-reasons",
    "--aadr-sample-id", "research_sample", "--aadr-sex", "U",
    "--indel-manifest", "myheritage_v3=manifests/matching chip.csv",
  ]);
  assert.ok(!wgsCommand("dna-test-files", "microarray-generate", { indel_format: "myheritage_v3" }).includes("--indel-manifest"));
  assert.ok(!wgsCommand("dna-test-files", "microarray-generate", { indel_manifest: "chip.csv" }).includes("--indel-manifest"));
});

test("Classic submits blank Settings and output choosers without an outdir", () => {
  const context = { ...wgsContext({ out_dir: "" }), configValues: { output_directory: "" } };
  const action = wgsPages.find(({ id }) => id === "info-bam").sections
    .flatMap(({ actions }) => actions ?? []).find(({ serverOperation }) => serverOperation?.operation === "qc/coverage");
  assert.equal(renderedCommand(action.command, context).arguments.includes("--outdir"), false);
});

test("WGSExtract region buttons write each checked format for their region", () => {
  assert.deepEqual(wgsCommand("extract", "region-ymt"), [
    "reads", "region", "--input", "sample.bam", "--target", "ymt", "--formats", "bam",
  ]);
  assert.deepEqual(wgsCommand("extract", "region-mt", { out_dir: "out" }, { extract_formats: ["vcf", "fasta", "bam"] }), [
    "reads", "region", "--input", "sample.bam", "--target", "mt", "--formats", "bam,fasta,vcf", "--outdir", "out",
  ]);
  // Autosomes and X was offered by mistake; Unmapped sits in the row instead.
  assert.equal(wgsAction("extract", "region-autox"), undefined);
});

test("WGSExtract Unmapped always writes its FASTQs, whatever formats are checked", () => {
  const extractPage = "extract";
  assert.deepEqual(wgsCommand(extractPage, "unmapped", { out_dir: "out" }, { extract_formats: ["vcf", "fasta"] }), [
    "reads", "extract", "--region", "unmapped", "--input", "sample.bam", "--fastq", "--outdir", "out",
  ]);
});

test("WGSExtract BAM Subset takes the subset fraction, the WES regions or both", () => {
  const extractPage = "extract";
  assert.deepEqual(wgsCommand(extractPage, "bam-subset", { extract_extra: "0.1" }), [
    "reads", "subset", "--input", "sample.bam", "--fraction", "0.1",
  ]);
  assert.deepEqual(wgsCommand(extractPage, "bam-subset", {}, { extract_wes: ["--wes"] }), [
    "reads", "subset", "--input", "sample.bam", "--wes",
  ]);
  assert.deepEqual(wgsCommand(extractPage, "bam-subset", { extract_extra: "0.5" }, { extract_wes: ["--wes"] }), [
    "reads", "subset", "--input", "sample.bam", "--fraction", "0.5", "--wes",
  ]);
});

test("WGSExtract Detailed WES Coverage reports depth over the library's exome regions", () => {
  assert.deepEqual(wgsCommand("info-bam", "detailed-wes-coverage", { out_dir: "out" }), [
    "qc", "coverage", "--wes", "--input", "sample.bam", "--outdir", "out",
  ]);
});

test("WGSExtract yFull writes the T2T Y and MT BAM from the chosen BAM/CRAM", () => {
  assert.deepEqual(wgsCommand("origins", "yfull-generate", { out_dir: "out" }), [
    "reads", "extract", "--region", "ymt", "--input", "sample.bam", "--t2t", "--outdir", "out",
  ]);
});

test("#1721: rendered extraction sends associated scope only to Y and Y+MT, without primary-only presets", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  const { localizeManifest } = await import("../dist/shared/localization.js");
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderPage } = await import("../dist/web/src/client/view/page.js");
  const extract = wgsPages.find((page) => page.id === "extract");
  const sections = extract.sections.filter(({ id }) => id === "extract-inputs");
  const english = parseFlatToml(readFileSync(new URL("../../examples/WGSExtract/strings/strings.en.toml", import.meta.url), "utf8"));
  const manifest = localizeManifest({ pages: [{ ...extract, sections }] }, english);
  const [page] = manifest.pages;
  const flag = "--y-scope=associated";
  Object.assign(state, createInitialState(), {
    manifest,
    uiMode: "basic",
    fieldValues: { bam_path: "/genomes/sample.bam" },
    checkedOptions: { extract_formats: new Set(["bam", "vcf"]) },
  });
  const render = () => {
    const invocations = new Map();
    return { html: renderPage(page, invocations), invocations };
  };
  const args = ({ html, invocations }, id) => {
    const key = html.match(new RegExp(`data-action-id="${id}"[^>]+data-action-key="([^"]+)"`))?.[1];
    const invocation = invocations.get(key);
    assert.ok(invocation, `rendered ${id} button has an invocation`);
    return renderedCommand(invocation.action.command, invocation.context).arguments;
  };
  const basic = render();
  assert.match(basic.html, /Include Y-associated contigs/);
  assert.ok(basic.html.indexOf("data-check-group=\"extract_formats\"") < basic.html.indexOf("data-action-id=\"region-mt\""));
  assert.ok(!args(basic, "region-y").includes(flag));

  state.uiMode = "advanced";
  state.sectionExpansion["extract/extract-inputs"] = true;
  state.checkedOptions.extract_poz = new Set(["--poz"]);
  state.checkedOptions.extract_ybrowse = new Set(["--ybrowse"]);
  assert.deepEqual(args(render(), "region-y").slice(-2), ["--poz", "--ybrowse"]);

  state.checkedOptions.extract_y_scope = new Set([flag]);
  const associated = render();
  assert.match(associated.html, /data-check-group="extract_y_scope"[^>]+checked/);
  assert.match(associated.html, /data-check-group="extract_poz"[^>]+disabled/);
  assert.match(associated.html, /data-check-group="extract_ybrowse"[^>]+disabled/);
  for (const id of ["region-y", "region-ymt"]) {
    const argv = args(associated, id);
    assert.ok(argv.includes(flag));
    assert.ok(!argv.includes("--poz") && !argv.includes("--ybrowse"));
  }
  for (const id of ["region-mt", "unmapped"]) {
    assert.ok(!args(associated, id).includes(flag));
  }
});

test("WGSExtract targeted opt-ins are restricted to the relevant commands", () => {
  const extractPage = "extract";
  const choices = {
    extract_poz: ["--poz"], extract_ybrowse: ["--ybrowse"],
    gatk_scatter: ["--scatter"], realign_keep_fastq: ["--keep-fastq"],
  };
  for (const [page, action, flag] of [
    ["extract", "region-y", "--poz"], ["extract", "region-y", "--ybrowse"],
    ["extract", "vcf-gatk", "--scatter"],
    ["extract", "realign", "--keep-fastq"],
  ]) {
    assert.ok(wgsCommand(page, action, {}, choices).includes(flag));
  }
  assert.ok(!wgsCommand(extractPage, "custom", {}, choices).some((arg) => ["--poz", "--ybrowse", "--fastq"].includes(arg)));
  // --poz and --ybrowse apply only to Y-only; the CLI refuses them elsewhere.
  for (const action of ["region-mt", "region-ymt", "unmapped"]) {
    assert.ok(!wgsCommand("extract", action, {}, choices).some((arg) => ["--poz", "--ybrowse"].includes(arg)));
  }
  assert.ok(!wgsCommand("extract", "vcf-call", {}, choices).includes("--scatter"));
  assert.deepEqual(wgsCommand("fastq", "multiqc", {
    multiqc_input: "reports with spaces", out_dir: "new reports",
  }, { multiqc_force: ["--force"] }), [
    "qc", "multiqc", "--input", "reports with spaces", "--outdir", "new reports", "--force",
  ]);
  assert.deepEqual(wgsCommand("fastq", "multiqc-directory", {
    multiqc_directory: "directory with spaces", out_dir: "new reports",
  }), [
    "qc", "multiqc", "--input", "directory with spaces", "--outdir", "new reports",
  ]);
  assert.deepEqual(wgsCommand("fastq", "multiqc-metrics", {
    multiqc_directory: "directory with spaces", out_dir: "new reports",
  }), [
    "qc", "multiqc", "--metrics-only", "--input", "directory with spaces", "--outdir", "new reports",
  ]);
});

test("WGSExtract FastQC runs on R1, adds R2 when chosen and merges with MultiQC only when asked", () => {
  const page = wgsPages.find((item) => item.id === "fastq");
  const action = page.sections.flatMap((section) => section.actions ?? []).find((item) => item.id === "fastqc");
  assert.equal(action.command.executable, "{{bundleRoot}}/scripts/run-wgsextract.sh");
  assert.deepEqual(wgsCommand("fastq", "fastqc", { fastq_r1: "reads R1.fq.gz" }), ["qc", "fastqc", "--input", "reads R1.fq.gz"]);
  assert.deepEqual(wgsCommand("fastq", "fastqc", { fastq_r1: "r1.fq.gz", fastq_r2: "r2.fq.gz", out_dir: "qc out" }, {
    fastqc_multiqc: ["--multiqc"],
  }), ["qc", "fastqc", "--input", "r1.fq.gz", "--r2", "r2.fq.gz", "--outdir", "qc out", "--multiqc"]);
});

test("WGSExtract Run Haplogrep uses the Haplogrep installed with the CLI and default trees", () => {
  assert.deepEqual(wgsCommand("info-bam", "run-haplogrep"), ["lineage", "mt", "--input", "sample.bam", "--tree-links", "--tree", "mitoleaf-rcrs,mitotree-rcrs,phylotree-fu-rcrs,phylotree-rcrs,yfull-mtree-rcrs"]);
});

test("WGSExtract Realign re-aligns the BAM/CRAM chosen in Inputs", () => {
  assert.deepEqual(wgsCommand("extract", "realign", { realign_ref: "new.fa", fastq_r1: "ignored.fq" }), [
    "reads", "realign", "--input", "sample.bam", "--ref", "new.fa",
  ]);
});

test("WGSExtract Detailed Coverage adds the depth bins and, once run, only shows them again", async () => {
  const { isActionVisible } = await import("../dist/shared/rendering.js");
  const page = wgsPages.find((item) => item.id === "info-bam");
  // Owner's reorganization: the coverage buttons and their status data source have their own Breadth of Coverage card.
  const section = page.sections.find((item) => item.id === "coverage");
  // No BAM chosen leaves --input out (Windows PowerShell 5.1 drops an empty argument): nothing is current.
  assert.deepEqual(section.dataSource.arguments, ["--json", "qc", "coverage", "--status"]);
  assert.deepEqual(section.dataSource.optionalArguments, [["--input", "{{bam_path}}"], ["--outdir", "{{out_dir}}"]]);
  const { values } = await import("../../examples/WGSExtract/transforms/coverage-status.mjs");
  assert.deepEqual(values({ details: { current: true } }), { values: { coverage_done: "true" } });
  assert.deepEqual(values({ details: { current: false } }), { values: { coverage_done: "false" } });
  assert.deepEqual(section.actions.map((action) => action.id), [
    "coverage-sample", "calculate-coverage", "calculate-coverage-shown", "detailed-wes-coverage", "coverage-by-bed",
  ]);
  const [run, shown] = ["calculate-coverage", "calculate-coverage-shown"].map((id) => section.actions.find((action) => action.id === id));
  for (const action of [run, shown]) {
    assert.deepEqual(wgsCommand("info-bam", action.id), ["qc", "coverage", "--with-bins", "--input", "sample.bam"]);
    assert.equal(action.serverOperation.parameters.with_bins, true);
  }
  assert.equal(run.estimatedDurationMinutes, 120);
  assert.equal(shown.estimatedDurationMinutes, undefined);
  assert.notEqual(shown.tooltip, run.tooltip);

  const visible = (done) => section.actions
    .filter((action) => isActionVisible(action, { fieldValues: { coverage_done: done } }))
    .map((action) => action.id)
    .filter((id) => id.startsWith("calculate-coverage"));
  assert.deepEqual(visible("false"), ["calculate-coverage"]);
  assert.deepEqual(visible(""), ["calculate-coverage"]);
  assert.deepEqual(visible("true"), ["calculate-coverage-shown"]);
});

test("WGSExtract BAM Information puts Viewer after Detailed Info, and Coverage has its own Breadth of Coverage card", async () => {
  globalThis.localStorage = { getItem() { return null; }, setItem() {} };
  globalThis.window = { innerHeight: 900 };
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderSection } = await import("../dist/web/src/client/view/page.js");
  const page = wgsPages.find((item) => item.id === "info-bam");
  const section = page.sections.find((item) => item.id === "info-commands");
  const coverage = page.sections.find((item) => item.id === "coverage");
  const viewer = section.actions.find((action) => action.id === "view-bam");

  assert.equal(viewer.viewerInput, "bam_path");
  assert.notEqual(viewer.advancedOnly, true);
  assert.equal(viewer.row, undefined);
  assert.notEqual(coverage.advancedOnly, true, "Breadth of Coverage shows in Basic");

  for (const uiMode of ["basic", "advanced"]) {
    Object.assign(state, createInitialState(), {
      manifest: { id: "wgs-extract", pages: wgsPages },
      uiMode,
      fieldValues: { bam_path: "/genomes/sample.bam" },
      labels: { actionMissingInputsFormat: "Missing: %{inputs}", actionUnavailableTitle: "Unavailable" },
    });
    if (uiMode === "advanced") {
      state.sectionExpansion["info-bam/info-commands"] = true;
      state.sectionExpansion["info-bam/coverage"] = true;
    }
    const html = renderSection(section, page);
    const rowsOf = (markup) => [...markup.matchAll(/<div class="action-row">([\s\S]*?)<\/div>/g)].map(([, body]) =>
      [...body.matchAll(/data-action-id="([^"]+)"/g)].map(([, id]) => id),
    );
    const rows = rowsOf(html);
    assert.deepEqual(rows, [["basic-info", "detailed-info", "show-header", "view-bam", ...(uiMode === "advanced" ? ["bam-identify"] : [])]], `${uiMode} Information`);
    assert.deepEqual(
      rowsOf(renderSection(coverage, page)),
      [uiMode === "basic"
        ? ["calculate-coverage", "detailed-wes-coverage"]
        : ["coverage-sample", "calculate-coverage", "detailed-wes-coverage", "coverage-by-bed"]],
      `${uiMode} Breadth of Coverage`,
    );
    assert.match(html, /data-action-id="view-bam"\s+data-viewer-input="bam_path"/);
    assert.doesNotMatch(html, /data-action-id="view-bam"[^>]*disabled/);
  }

  state.fieldValues = { bam_path: "" };
  const disabledHtml = renderSection(section, page);
  assert.match(disabledHtml, /data-action-id="view-bam"[^>]*disabled/);
});

test("WGSExtract Advanced CLI actions pass only the options that are set", () => {
  assert.deepEqual(wgsCommand("extract", "bam-merge", { merge_input_1: "lane1.bam", merge_input_2: "lane2.bam" }), [
    "reads", "merge", "lane1.bam", "lane2.bam",
  ]);
  assert.deepEqual(wgsCommand("extract", "bam-merge", { merge_input_1: "a.bam", merge_input_2: "b.bam", merge_input_3: "c.bam", merge_sample: "HG002" }, { merge_cram: ["--cram"] }), [
    "reads", "merge", "a.bam", "b.bam", "c.bam", "--cram", "--sample", "HG002",
  ]);
  assert.deepEqual(wgsCommand("info-bam", "typing-str", { str_sex: "female" }), ["health", "repeats", "--input", "sample.bam", "--sex", "female"]);
  assert.deepEqual(wgsCommand("extract-fastq", "align", { fastq_r1: "r1.fq", align_platform: "ont" }, { align_gpu: ["--gpu"] }), [
    "reads", "align", "--r1", "r1.fq", "--ref", "ref.fa", "--format", "BAM", "--platform", "ont", "--gpu",
  ]);
  assert.deepEqual(wgsCommand("info-bam", "run-haplogrep", { qc_min_depth: "5" }, { haplogrep_tree: ["phylotree-fu-rcrs", "mitotree-rcrs"] }), [
    "lineage", "mt", "--input", "sample.bam", "--tree-links", "--tree", "mitotree-rcrs,phylotree-fu-rcrs", "--qc-min-depth", "5",
  ]);
});

test("WGSExtract Library install buttons become confirmed deletes once installed", () => {
  const library = wgsPages.find((item) => item.id === "library");
  const datasets = wgsPages.find((item) => item.id === "datasets");
  const refDataTable = library.sections.find((section) => section.id === "databases-tools")
    .controls.find((control) => control.id === "reference_data");
  const rowActions = refDataTable.rowActions;
  const rowMatch = (action, placeholder) => (action.visibleWhen ?? []).find((rule) => rule.placeholder === placeholder)?.equals;
  const statusMatch = (action, status) => (action.visibleWhen ?? []).some((rule) => rule.placeholder === "row.status" && (rule.equals === status || rule.in?.includes(status)));
  const deletableRows = ["dbsnp", "annotation-vcf", "ancestry-reference", "yleaf-tables", "haplogrep-trees", "ybrowse", "vep", "spliceai", "alphamissense", "pharmgkb"];
  for (const rowID of deletableRows) {
    const install = rowActions.find((action) => rowMatch(action, "row.id") === rowID && statusMatch(action, "missing"));
    assert.ok(install, `${rowID} has an install/download row action`);
    const remove = rowActions.find((action) => rowMatch(action, "row.id") === rowID && statusMatch(action, "installed") && action.role === "destructive");
    assert.ok(remove, `${rowID} has a destructive delete row action once installed`);
    assert.ok(remove.confirm?.message, `${remove.id} asks first`);
    const dataset = install.command.arguments[2];
    assert.ok(dataset && !dataset.startsWith("-"), `${install.id} names a dataset`);
    assert.deepEqual(remove.command.arguments.slice(0, 3), ["data", "remove", dataset], `${remove.id} removes the same dataset`);
  }
  // An outdated dbSNP release can be updated or deleted via its build selector.
  const outdated = rowActions.filter((action) => rowMatch(action, "row.id") === "dbsnp" && statusMatch(action, "update-available"));
  assert.deepEqual(outdated.map((action) => action.id), ["dbsnp-download", "dbsnp-delete"]);
  // Required bootstrap has no delete button once installed.
  assert.equal(rowActions.some((action) => rowMatch(action, "row.id") === "bootstrap" && action.role === "destructive"), false);
  // Test dataset on Datasets page still toggles between install and confirmed delete.
  const testActions = datasets.sections.find((section) => section.id === "test-dataset").actions;
  const testDelete = testActions.find((action) => action.id === "test-dataset-delete");
  assert.ok(testDelete?.confirm?.message && testDelete.role === "destructive");
  assert.ok(!JSON.stringify(wgsPages).includes("vep_cache_path"), "the VEP cache lives in the library");
});

test("#2685: renderPage deduplicates repeated Missing captions while keeping disabled state, tooltips, and aria-describedby", async () => {
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderPage } = await import("../dist/web/src/client/view/page.js");
  const page = wgsPages.find((entry) => entry.id === "info-bam");
  Object.assign(state, createInitialState(), {
    manifest: { id: "wgs-extract", pages: wgsPages },
    bundleRootPath: "/bundle",
    uiMode: "basic",
    fieldValues: { bam_path: "" },
    labels: {
      actionMissingInputsFormat: "Missing: %{inputs}",
      actionUnavailableTitle: "Unavailable",
      actionEstimateLabelFormat: "Estimated time: about %{duration}",
    },
  });
  const html = renderPage(page);
  // Visible Missing captions should be shown once on the page instead of repeated under every button.
  const visibleMissing = [
    ...(html.match(/class="action-status">Missing:[^<]*</g) ?? []),
    ...(html.match(/class="action-row-status">Missing:[^<]*</g) ?? []),
  ];
  assert.equal(visibleMissing.length, 1, `expected 1 visible Missing caption on info-bam, got ${visibleMissing.length}`);
  assert.match(visibleMissing[0], /class="action-row-status">Missing:/);
  // Every disabled button still carries aria-describedby pointing to its hidden status span and its tooltip.
  const hiddenStatuses = [...html.matchAll(/<span id="(action-status-[^"]+)" hidden>Missing:[^<]+<\/span>/g)].map(([, id]) => id);
  assert.ok(hiddenStatuses.length >= 9, `expected hidden status spans for all 9 disabled buttons, got ${hiddenStatuses.length}`);
  for (const statusID of hiddenStatuses) {
    assert.match(html, new RegExp(`aria-describedby="[^"]*${statusID}[^"]*"`));
  }
  assert.match(html, /data-tooltip="[^"]*Missing:/);
});

test("#2685: global setup banner yields when the active page already shows a Run Setup prompt", async () => {
  const { createInitialState, state } = await import("../dist/web/src/client/state.js");
  const { renderSetupGlobalStatusBar } = await import("../dist/web/src/client/view/setup.js");
  Object.assign(state, createInitialState(), {
    manifest: {
      displayName: "WGS Extract",
      setup: { steps: [{ id: "install", kind: "setupScript", label: "Install" }] },
    },
    labels: {
      setupTitle: "Setup",
      setupRunButtonTitle: "Run Setup",
      setupStatusReadyTitle: "Review and run the setup steps.",
    },
  });
  assert.match(renderSetupGlobalStatusBar(false), /data-setup-global-start/);
  assert.equal(renderSetupGlobalStatusBar(true), "");
});

test("#2685: Classic styles space checkbox info tooltips, separate inline control rows, and confine grid tables", async () => {
  const { readFileSync } = await import("node:fs");
  const css = readFileSync(new URL("../web/styles.css", import.meta.url), "utf8");
  assert.match(css, /\.checkbox-group label > span > \.tooltip\s*\{[^}]*margin-inline-start:\s*6px/);
  assert.match(css, /\.control-row\s*\{[^}]*align-items:\s*flex-start;[^}]*gap:\s*var\(--space-3\)\s+32px/);
  assert.match(css, /\.library-list\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\);[^}]*min-width:\s*0/);
  assert.match(css, /\.table-wrap\s*\{[^}]*min-width:\s*0;[^}]*max-width:\s*100%/);
});
