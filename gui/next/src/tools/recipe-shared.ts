import { message } from "../locale.ts";
import { choice, field, segments, toggle, type Recipe } from "./recipe-types.ts";

export const evidence = segments(
  "reference_evidence",
  "next.data.recipe.matching-sites-too",
  [choice("none", "next.data.recipe.variants-only"), choice("gvcf", "next.data.recipe.also-a-gvcf")],
  "next.data.recipe.also-write-a-gvcf-with-reference"
);
export const alignmentFormat = segments(
  "format",
  "next.data.recipe.output",
  [choice("BAM", "next.data.recipe.bam"), choice("CRAM", "next.data.recipe.cram")],
  "next.data.recipe.cram-needs-the-exact-reference-to"
);
export const tableFormat = segments("table_format", "next.data.recipe.table-format", [
  choice("tsv", "next.data.recipe.tsv"),
  choice("parquet", "next.data.recipe.parquet"),
]);
export const region = field("region", "next.data.recipe.region", "next.data.recipe.leave-blank-for-the-whole-input");
export const html = field(
  "html",
  "next.data.recipe.also-save-an-html-report",
  "next.data.recipe.save-a-browsable-report-in-addition"
);
// pbsv calls one region at a time; the other structural-variant callers take several or a BED.
export const svRegion = field("region", "next.data.recipe.region", "next.data.field.sv-region-help");
export const panelRegion = field(
  "region",
  "next.data.recipe.region",
  "next.data.recipe.choose-coordinates-such-as-chr1-if"
);
export const ref = field("ref", "next.data.recipe.reference", "next.data.recipe.use-a-matching-local-fasta-or");
export const targetReference = field(
  "ref",
  "next.data.recipe.target-reference",
  "next.data.recipe.choose-an-installed-fasta-or-browse"
);
export const aligner = field(
  "aligner",
  "next.data.recipe.aligner",
  "next.data.recipe.auto-chooses-a-local-aligner-for"
);
export const faster = toggle(
  "fast",
  "next.data.recipe.faster-preset",
  "next.data.recipe.switches-to-bwa-mem3-s-faster"
);
export const yScope = segments(
  "y_scope",
  "next.data.recipe.y-chromosome-scope",
  [
    choice("primary", "next.data.recipe.primary-chromosome"),
    choice("associated", "next.data.recipe.also-associated-contigs"),
  ],
  "next.data.recipe.associated-contigs-depend-on-the-verified"
);

export const scoreChoices = [
  choice(
    "gnomad",
    "next.data.recipe.gnomad-frequencies",
    "next.data.recipe.observed-allele-frequencies-in-reference-populations"
  ),
  choice("revel", "next.data.recipe.revel", "next.data.recipe.a-prediction-for-missense-changes"),
  choice("alphamissense", "next.data.recipe.alphamissense", "next.data.recipe.a-model-of-how-missense-changes"),
  choice("cadd", "next.data.recipe.cadd", "next.data.recipe.an-integrated-prediction-of-a-variant"),
  choice("spliceai", "next.data.recipe.spliceai", "next.data.recipe.a-prediction-of-changes-to-rna"),
  choice("gerp", "next.data.recipe.gerp-conservation", "next.data.recipe.evolutionary-constraint-at-a-position"),
  choice(
    "phylop",
    "next.data.recipe.phylop-conservation",
    "next.data.recipe.conservation-or-acceleration-across-species"
  ),
] as const;

export const chainSteps = [
  choice(
    "clinvar",
    "next.data.recipe.clinvar",
    "next.data.recipe.classifications-that-laboratories-and-researchers-have"
  ),
  ...scoreChoices,
  choice("vep", "next.data.recipe.vep", "next.data.recipe.genes-transcripts-and-predicted-consequences"),
  choice("pharmgkb", "next.data.recipe.pharmgkb", "next.data.recipe.published-drug-response-annotations"),
  choice("regulatory", "next.data.recipe.regulatory-annotation", "next.data.recipe.local-regulatory-tracks"),
];
export const gtexExport = choice(
  "gtex",
  "next.data.recipe.export-gtex-associations-last",
  "next.data.recipe.writes-a-separate-tsv-after-the"
);
export const scoreCaveat = "next.data.recipe.population-frequency-describes-observations-prediction-and";
export const chainOptions = [
  region,
  field("bed", "next.data.recipe.bed-panel", "next.data.recipe.use-a-local-bed-file-instead"),
  toggle(
    "continue_on_error",
    "next.data.recipe.continue-on-error",
    "next.data.recipe.keep-successful-annotations-and-report-failed"
  ),
  toggle(
    "keep_intermediates",
    "next.data.recipe.keep-intermediates",
    "next.data.recipe.keep-intermediate-vcfs-after-a-successful"
  ),
  toggle("to_table", "next.data.recipe.also-export-a-variant-table"),
  tableFormat,
];

export const combinedScores: Recipe = {
  action: "next.data.recipe.annotate",
  output: "next.data.recipe.one-annotated-vcf",
  topic: "health",
  summary: "next.data.recipe.add-population-frequencies-and-prediction-scores",
  lesson: "next.data.recipe.choose-the-sources-to-combine-the",
  caveat: scoreCaveat,
  rows: [
    {
      name: "annotations",
      label: "next.data.recipe.which-scores",
      control: "checklist",
      choices: scoreChoices,
      get help() {
        return message("next.recipe.annotationOrder");
      },
      reorder: true,
    },
    ...chainOptions.slice(2, 4),
  ],
};

export const recipe = (action: string, output: string, lesson: string, ...rows: Recipe["rows"]): Recipe => ({
  action,
  output,
  get summary() {
    const text = message(lesson);
    return text.split(/(?<=\.)\s+(?=\p{Lu})/u, 1)[0] ?? text;
  },
  lesson,
  rows,
});
