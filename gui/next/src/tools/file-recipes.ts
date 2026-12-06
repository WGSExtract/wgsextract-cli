import type { Recipe, RecipeField } from "./recipe-types.ts";
import { message } from "../locale.ts";
import type { Draft } from "./schema.ts";

const field = (name: string, label: string, help: string): RecipeField => ({ name, label, help });
const builds = [
  { value: "38", label: "next.data.recipe.grch38" },
  { value: "37", label: "next.data.recipe.grch37" },
  { value: "t2t", label: "next.data.recipe.t2t-chm13-v2" },
  { value: "36", label: "next.data.recipe.ncbi36" },
];
const html = field(
  "html",
  "next.data.recipe.also-save-an-html-report",
  "next.data.recipe.save-a-browsable-report-in-addition"
);
const outdir = field("outdir", "next.data.recipe.output-folder", "next.data.recipe.choose-where-to-save-the-new");

export const fileRecipes = {
  "fastq/merge": {
    rows: [
      field(
        "input",
        "next.data.recipe.a-fastq-from-the-sample",
        "next.data.recipe.choose-one-fastq-matching-files-are"
      ),
      field(
        "merge_lanes",
        "next.data.recipe.join-sequencing-lanes",
        "next.data.recipe.combine-lanes-from-the-same-run"
      ),
      field(
        "merge_runs",
        "next.data.recipe.join-sequencing-runs",
        "next.data.recipe.combine-reads-from-different-flowcells-of"
      ),
      field(
        "interleave",
        "next.data.recipe.interleave-read-pairs",
        "next.data.recipe.write-read-and-read-alternately-into"
      ),
      outdir,
    ],
    action: "next.data.recipe.merge-fastq-files",
    output: "next.data.recipe.new-compressed-fastq-files",
    topic: "sequencing",
    summary: "next.data.recipe.combine-lanes-or-sequencing-runs-for",
    lesson: "next.data.recipe.choose-at-least-one-merge-option",
  },
  "reads/split": {
    rows: [
      field("input", "next.data.recipe.fastq-to-split", "next.data.recipe.choose-the-file-containing-the-reads"),
      field(
        "split_pairs",
        "next.data.recipe.separate-paired-reads",
        "next.data.recipe.split-interleaved-reads-into-read-and"
      ),
      field(
        "split_lanes",
        "next.data.recipe.separate-sequencing-lanes",
        "next.data.recipe.write-the-reads-from-each-lane"
      ),
      field(
        "split_runs",
        "next.data.recipe.separate-sequencing-runs",
        "next.data.recipe.write-the-reads-from-each-flowcell"
      ),
      outdir,
    ],
    action: "next.data.recipe.split-fastq-file",
    output: "next.data.recipe.new-compressed-fastq-files",
    topic: "sequencing",
    summary: "next.data.recipe.separate-the-reads-in-one-fastq",
    lesson: "next.data.recipe.choose-at-least-one-split-option",
  },
  "microarray/compare": {
    rows: [
      field("input", "next.data.recipe.first-dna-test-file", "next.data.recipe.choose-a-raw-genotype-file-in"),
      field("input2", "next.data.recipe.second-dna-test-file", "next.data.recipe.choose-the-other-raw-genotype-file"),
      html,
      outdir,
    ],
    action: "next.data.recipe.compare-dna-test-files",
    output: "next.data.recipe.mismatch-table-and-optional-html-report",
    topic: "files",
    summary: "next.data.recipe.compare-the-genotype-calls-shared-by",
    lesson: "next.data.recipe.different-chip-versions-test-different-markers",
  },
  "microarray/liftover": {
    rows: [
      field("input", "next.data.recipe.dna-test-file", "next.data.recipe.choose-the-raw-genotype-file-whose"),
      {
        ...field("target", "next.data.recipe.target-build", "next.data.recipe.choose-the-build-to-write-the"),
        control: "select",
        choices: builds,
        unset: "next.data.recipe.choose-a-build",
      },
      {
        ...field("source_build", "next.data.recipe.source-build", "next.data.recipe.use-the-detected-build-unless-you"),
        control: "select",
        choices: builds,
        unset: "next.data.recipe.use-detected-build",
      },
      outdir,
    ],
    action: "next.data.recipe.change-reference-build",
    output: "next.data.recipe.new-dna-test-file-on-the",
    topic: "reference",
    summary: "next.data.recipe.move-the-coordinates-in-a-raw",
    lesson: "next.data.recipe.the-vendor-layout-is-preserved-markers",
  },
  "microarray/merge": {
    rows: [
      "inputs",
      {
        ...field(
          "conflict",
          "next.data.recipe.when-calls-disagree",
          "next.data.recipe.choose-how-to-handle-markers-with"
        ),
        control: "segments",
        choices: [
          { value: "nocall", label: "next.data.recipe.leave-blank" },
          { value: "priority", label: "next.data.recipe.use-first-call" },
          { value: "majority", label: "next.data.recipe.use-majority-call" },
        ],
      },
      field(
        "formats",
        "next.data.recipe.additional-vendor-formats",
        "next.data.recipe.optionally-enter-comma-separated-styles-such"
      ),
      html,
      outdir,
    ],
    action: "next.data.recipe.merge-dna-test-files",
    output: "next.data.recipe.combined-genotype-table-and-conflict-report",
    topic: "files",
    summary: "next.data.recipe.combine-raw-dna-test-files-from",
    lesson: "next.data.recipe.choose-two-to-ten-files-with",
  },
  "vcf/unindex": {
    rows: ["vcf_input"],
    action: "next.data.recipe.remove-variant-index",
    output: "next.data.recipe.index-removed-variant-file-unchanged",
    topic: "files",
    summary: "next.data.recipe.remove-the-index-that-lets-tools",
    lesson: "next.data.recipe.you-can-build-the-index-again",
    caveat: "next.data.recipe.this-deletes-the-index-file-the",
  },
  "vcf/gvcf-to-vcf": {
    rows: [
      "vcf_input",
      field("output", "next.data.recipe.variant-vcf-to-save", "next.data.recipe.choose-a-new-vcf-gz-file"),
      outdir,
    ],
    action: "next.data.recipe.convert-gvcf-to-vcf",
    output: "next.data.recipe.compressed-vcf-of-variant-calls",
    topic: "variants",
    summary: "next.data.recipe.keep-the-variant-calls-in-a",
    lesson: "next.data.recipe.keep-the-original-gvcf-if-you",
  },
  "vcf/variantqc": {
    rows: [
      "vcf_input",
      field(
        "extra_vcf",
        "next.data.recipe.additional-vcf-files",
        "next.data.recipe.include-other-variant-files-in-the"
      ),
      field("pedigree", "next.data.recipe.pedigree-file", "next.data.recipe.optionally-choose-a-ped-file-for"),
      field("ref", "next.data.recipe.matching-reference", "next.data.recipe.choose-a-local-reference-fasta-or"),
      outdir,
    ],
    action: "next.data.recipe.run-discvrseq-variantqc",
    output: "next.data.recipe.interactive-html-variant-quality-report",
    topic: "variants",
    summary: "next.data.recipe.use-the-installed-discvrseq-variantqc-tool",
    lesson: "next.data.recipe.the-report-helps-compare-variant-sets",
  },
  "vcf/granite-qc": {
    rows: [
      "vcf_input",
      field("pedigree", "next.data.recipe.pedigree-json", "next.data.recipe.optional-for-basic-metrics-for-trio"),
      field("samples", "next.data.recipe.samples-to-check", "next.data.recipe.enter-comma-separated-sample-ids-or"),
      field(
        "trio_errors",
        "next.data.recipe.count-trio-inheritance-errors",
        "next.data.recipe.report-calls-inconsistent-with-the-recorded"
      ),
      outdir,
    ],
    action: "next.data.recipe.run-granite-qc",
    output: "next.data.recipe.variant-quality-metrics",
    topic: "variants",
    summary: "next.data.recipe.use-the-installed-granite-tool-to",
    lesson: "next.data.recipe.a-trio-check-needs-a-pedigree",
  },
  "ref/count-ns": {
    rows: [
      field("ref", "next.data.recipe.reference-fasta", "next.data.recipe.choose-a-local-fasta-file-or"),
      field("outdir", "next.data.recipe.report-folder", "next.data.recipe.leave-blank-to-write-the-count"),
    ],
    action: "next.data.recipe.count-n-bases",
    output: "next.data.recipe.n-run-counts-and-bins-in",
    topic: "reference",
    summary: "next.data.recipe.count-unknown-bases-marked-n-in",
    lesson: "next.data.recipe.a-run-of-n-bases-describes",
  },
} satisfies Readonly<Record<FileOperation, Recipe>>;

export function fileRecipeErrors(op: string, drafts: Record<string, Draft>): Record<string, string> {
  const toggles =
    op === "fastq/merge"
      ? ["merge_lanes", "merge_runs", "interleave"]
      : op === "reads/split"
        ? ["split_pairs", "split_lanes", "split_runs"]
        : [];
  if (toggles.length && !toggles.some((name) => drafts[name] === true))
    return { [toggles[0]]: message("next.tools.errors.chooseOption") };
  if (op === "microarray/liftover") {
    const errors: Record<string, string> = {};
    if (!drafts.input) errors.input = message("next.tools.errors.chooseDnaFile");
    if (!drafts.target) errors.target = message("next.tools.errors.chooseBuild");
    return errors;
  }
  if (op === "microarray/merge" && String(drafts.inputs ?? "").split("\n").length > 10)
    return { inputs: message("next.tools.errors.limitFiles") };
  if (op === "vcf/granite-qc" && drafts.trio_errors === true && !drafts.pedigree)
    return { pedigree: message("next.tools.errors.parents") };
  return {};
}

const hidden: Readonly<Record<string, readonly string[]>> = {
  "microarray/liftover": ["targets", "values"],
  "vcf/variantqc": ["discvrseq_jar"],
  "vcf/granite-qc": ["granite_path"],
  "vcf/unindex": ["outdir"],
};

export const fileRecipeHidden = (op?: string) => (op && Object.hasOwn(hidden, op) ? hidden[op] : []);
import type { FileOperation } from "./file-catalog.ts";
