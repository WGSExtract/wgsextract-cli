import type { Recipe, RecipeField } from "./recipe-data.ts";
import type { Draft } from "./schema.ts";

const field = (name: string, label: string, help: string): RecipeField => ({ name, label, help });
const builds = [
  { value: "38", label: "GRCh38" },
  { value: "37", label: "GRCh37" },
  { value: "t2t", label: "T2T CHM13 v2.0" },
  { value: "36", label: "NCBI36" },
];
const html = field("html", "Also save an HTML report", "Save a browsable report in addition to the tabular results.");
const outdir = field(
  "outdir",
  "Output folder",
  "Choose where to save the new files, or leave blank to use the default."
);

export const fileRecipes = {
  "fastq/merge": {
    rows: [
      field("input", "A FASTQ from the sample", "Choose one FASTQ. Matching files are found beside it by file name."),
      field("merge_lanes", "Join sequencing lanes", "Combine lanes from the same run, keeping mates in order."),
      field("merge_runs", "Join sequencing runs", "Combine reads from different flowcells of this sample."),
      field("interleave", "Interleave read pairs", "Write Read 1 and Read 2 alternately into the same file."),
      outdir,
    ],
    action: "Merge FASTQ files",
    output: "New compressed FASTQ files",
    topic: "sequencing",
    summary: "Combine lanes or sequencing runs for one sample, or interleave its paired reads.",
    lesson: "Choose at least one merge option. The original read files are not modified.",
  },
  "fastq/split": {
    rows: [
      field("input", "FASTQ to split", "Choose the file containing the reads you want to separate."),
      field("split_pairs", "Separate paired reads", "Split interleaved reads into Read 1 and Read 2 files."),
      field("split_lanes", "Separate sequencing lanes", "Write the reads from each lane to its own file."),
      field("split_runs", "Separate sequencing runs", "Write the reads from each flowcell to its own file."),
      outdir,
    ],
    action: "Split FASTQ file",
    output: "New compressed FASTQ files",
    topic: "sequencing",
    summary: "Separate the reads in one FASTQ into mate, lane, or sequencing-run files.",
    lesson: "Choose at least one split option. The tool uses the read names and leaves the input unchanged.",
  },
  "microarray/compare": {
    rows: [
      field("input", "First DNA-test file", "Choose a raw genotype file in plain text, gzip, or ZIP format."),
      field("input2", "Second DNA-test file", "Choose the other raw genotype file you want to compare."),
      html,
      outdir,
    ],
    action: "Compare DNA-test files",
    output: "Mismatch table and optional HTML report",
    topic: "files",
    summary: "Compare the genotype calls shared by two raw DNA-test files and report differences.",
    lesson: "Different chip versions test different markers. The comparison does not establish relatedness.",
  },
  "microarray/liftover": {
    rows: [
      field("input", "DNA-test file", "Choose the raw genotype file whose coordinates you want to change."),
      {
        ...field("target", "Target build", "Choose the build to write. The matching liftOver chain must be installed."),
        control: "select",
        choices: builds,
        unset: "Choose a build",
      },
      {
        ...field("source_build", "Source build", "Use the detected build unless you know it is wrong."),
        control: "select",
        choices: builds,
        unset: "Use detected build",
      },
      outdir,
    ],
    action: "Change reference build",
    output: "New DNA-test file on the target build",
    topic: "reference",
    summary: "Move the coordinates in a raw DNA-test file to another reference build.",
    lesson: "The vendor layout is preserved. Markers without one matching position on the same chromosome are dropped.",
  },
  "microarray/merge": {
    rows: [
      "inputs",
      {
        ...field("conflict", "When calls disagree", "Choose how to handle markers with conflicting calls."),
        control: "segments",
        choices: [
          { value: "nocall", label: "Leave blank" },
          { value: "priority", label: "Use first call" },
          { value: "majority", label: "Use majority call" },
        ],
      },
      field(
        "formats",
        "Additional vendor formats",
        "Optionally enter comma-separated styles such as 23andme, ancestry, ftdna or myheritage."
      ),
      html,
      outdir,
    ],
    action: "Merge DNA-test files",
    output: "Combined genotype table and conflict report",
    topic: "files",
    summary: "Combine raw DNA-test files from one person on the same reference build.",
    lesson:
      "Choose two to ten files. With Use first call, the order shown decides which file takes priority. Majority needs more than half of the called files.",
  },
  "vcf/unindex": {
    rows: ["vcf_input"],
    action: "Remove variant index",
    output: "Index removed; variant file unchanged",
    topic: "files",
    summary: "Remove the index that lets tools jump to regions in a VCF or BCF without changing the variant file.",
    lesson: "You can build the index again. Tools that read specific regions may not work until then.",
    caveat: "This deletes the index file. The job server must explicitly allow destructive actions.",
  },
  "vcf/gvcf-to-vcf": {
    rows: [
      "vcf_input",
      field("output", "Variant VCF to save", "Choose a new .vcf.gz file or leave blank to use the default name."),
      outdir,
    ],
    action: "Convert gVCF to VCF",
    output: "Compressed VCF of variant calls",
    topic: "variants",
    summary: "Keep the variant calls in a gVCF and remove blocks that describe matching or uncalled positions.",
    lesson: "Keep the original gVCF if you need reference evidence for joint genotyping.",
  },
  "vcf/variantqc": {
    rows: [
      "vcf_input",
      field("extra_vcf", "Additional VCF files", "Include other variant files in the same report."),
      field("pedigree", "Pedigree file", "Optionally choose a PED file for sex- and family-aware metrics."),
      field("ref", "Matching reference", "Choose a local reference FASTA or library for the variant files."),
      outdir,
    ],
    action: "Run DISCVRSeq VariantQC",
    output: "Interactive HTML variant quality report",
    topic: "variants",
    summary: "Use the installed DISCVRSeq VariantQC tool to summarize quality metrics for one or more VCFs.",
    lesson: "The report helps compare variant sets and spot unusual metrics. It does not change the input files.",
  },
  "vcf/granite-qc": {
    rows: [
      "vcf_input",
      field("pedigree", "Pedigree JSON", "Optional for basic metrics. For trio error counts, include both parents."),
      field("samples", "Samples to check", "Enter comma-separated sample IDs, or leave blank to include every sample."),
      field("trio_errors", "Count trio inheritance errors", "Report calls inconsistent with the recorded parents."),
      outdir,
    ],
    action: "Run Granite QC",
    output: "Variant quality metrics",
    topic: "variants",
    summary: "Use the installed Granite tool to summarize variant calls for individual samples or families.",
    lesson: "A trio check needs a pedigree with parents. Inheritance errors can reflect call quality or sample issues.",
  },
  "ref/count-ns": {
    rows: [
      field("ref", "Reference FASTA", "Choose a local FASTA file, or use the reference FASTA in your settings."),
      field("outdir", "Report folder", "Leave blank to write the count tables beside the FASTA."),
    ],
    action: "Count N bases",
    output: "N-run counts and bins in two CSV files",
    topic: "reference",
    summary: "Count unknown bases marked N in a reference FASTA, including the lengths of consecutive runs.",
    lesson: "A run of N bases describes unknown sequence in this reference, not variants in a sample.",
  },
} satisfies Readonly<Record<FileOperation, Recipe>>;

export function fileRecipeErrors(op: string, drafts: Record<string, Draft>): Record<string, string> {
  const toggles =
    op === "fastq/merge"
      ? ["merge_lanes", "merge_runs", "interleave"]
      : op === "fastq/split"
        ? ["split_pairs", "split_lanes", "split_runs"]
        : [];
  if (toggles.length && !toggles.some((name) => drafts[name] === true))
    return { [toggles[0]]: "Choose at least one option." };
  if (op === "microarray/liftover") {
    const errors: Record<string, string> = {};
    if (!drafts.input) errors.input = "Choose a DNA-test file.";
    if (!drafts.target) errors.target = "Choose the target build.";
    return errors;
  }
  if (op === "microarray/merge" && String(drafts.inputs ?? "").split("\n").length > 10)
    return { inputs: "Choose no more than ten files." };
  if (op === "vcf/granite-qc" && drafts.trio_errors === true && !drafts.pedigree)
    return { pedigree: "Choose a pedigree JSON with parents to count trio inheritance errors." };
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
