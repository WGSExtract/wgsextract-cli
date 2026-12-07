import type { RecipeField } from "./recipe-types.ts";
import { localizedCopy } from "../locale.ts";

type FieldCopy = readonly [label: string, help?: string];
const copy: Readonly<Record<string, FieldCopy>> = {
  alignment: ["next.data.recipe.matching-alignment", "next.data.recipe.use-an-indexed-bam-or-cram"],
  allowed_signers: ["next.data.recipe.trusted-signers", "next.data.recipe.choose-an-openssh-allowed-signers-file"],
  am_file: ["next.data.recipe.local-alphamissense-data", "next.data.recipe.choose-an-alphamissense-vcf-for-this"],
  ancestry: [
    "next.data.recipe.also-estimate-ancestry",
    "next.data.recipe.estimate-the-genomes-superpopulation-using-the",
  ],
  ann_vcf: ["next.data.recipe.annotation-source", "next.data.recipe.choose-an-indexed-vcf-or-a"],
  annotation_only: [
    "next.data.recipe.skip-sample-confidence-outputs",
    "next.data.recipe.still-write-the-clinvar-annotations",
  ],
  annotations: ["next.data.recipe.steps-in-order", "next.data.recipe.each-step-adds-to-the-vcf"],
  attach_rg: [
    "next.data.recipe.name-read-groups-after-their-files",
    "next.data.recipe.rename-read-groups-even-when-the",
  ],
  bootstrap: ["next.data.recipe.resampling-runs", "next.data.recipe.used-to-estimate-intervals-enter-zero"],
  build: ["next.data.recipe.reference-build", "next.data.recipe.choose-the-build-used-by-your"],
  by: ["next.data.recipe.target-regions-bed", "next.data.recipe.measure-coverage-per-bed-interval-instead"],
  cache: ["next.data.recipe.save-inspection-metrics", "next.data.recipe.save-these-metrics-so-later-inspections"],
  cadd_file: ["next.data.recipe.local-cadd-data", "next.data.recipe.choose-the-whole-genome-cadd-score"],
  cadd_indel_file: [
    "next.data.recipe.local-cadd-data-for-indels",
    "next.data.recipe.choose-the-separate-cadd-table-for",
  ],
  call_reasons: ["next.data.recipe.explain-blanks", "next.data.recipe.also-write-a-separate-table-describing"],
  caller: ["next.data.recipe.caller", "next.data.recipe.choose-a-caller-supported-by-the"],
  catalog: ["next.data.recipe.repeat-catalog", "next.data.recipe.choose-a-local-file-that-describes"],
  catalog_format: ["next.data.recipe.catalog-format", "next.data.recipe.choose-how-to-read-a-bed"],
  chromosomes: ["next.data.recipe.chromosomes", "next.data.recipe.leave-blank-to-use-all-installed"],
  clinvar_file: ["next.data.recipe.local-clinvar-data", "next.data.recipe.leave-blank-to-use-the-matching"],
  cols: ["next.data.recipe.columns-to-copy", "next.data.recipe.for-a-tabular-source-specify-which"],
  combine_strands: ["next.data.recipe.combine-both-cpg-strands", "next.data.recipe.sum-each-cpg-into-one-row"],
  compress: ["next.data.recipe.compress-the-fasta", "next.data.recipe.write-a-compressed-indexed-diploid-fasta"],
  contamination: ["next.data.recipe.check-for-contamination", "next.data.recipe.also-run-haplocheck-a-variant-file"],
  cram: ["next.data.recipe.write-cram", "next.data.recipe.write-cram-instead-of-bam-keep"],
  detailed: [
    "next.data.recipe.include-detailed-file-facts",
    "next.data.recipe.inspect-file-contents-and-indexes-rather",
  ],
  device: ["next.data.recipe.compute-device", "next.data.recipe.choose-the-cpu-or-a-supported"],
  directory: ["next.data.recipe.sample-folder", "next.data.recipe.scan-this-folder-and-its-subfolders"],
  emit_nocall_blocks: [
    "next.data.recipe.write-no-call-blocks",
    "next.data.recipe.record-unread-stretches-explicitly-in-the",
  ],
  engine: ["next.data.recipe.engine", "next.data.recipe.the-matching-local-cache-must-use"],
  exclude_near_gaps: [
    "next.data.recipe.skip-calls-near-reference-gaps",
    "next.data.recipe.skip-variants-in-or-near-gaps",
  ],
  exons: ["next.data.recipe.exon-model-tsv-path", "next.data.recipe.choose-a-tsv-path-to-override"],
  export: ["next.data.recipe.findings-to-export", "next.data.recipe.also-write-the-gene-s-variants"],
  expr: ["next.data.recipe.include-expression", "next.data.recipe.keep-calls-that-match-a-bcftools"],
  extra_vcf: ["next.data.recipe.other-variant-files", "next.data.recipe.use-calls-from-the-same-sample"],
  fastq: ["next.data.recipe.also-write-fastq", "next.data.recipe.also-write-unmapped-read-pairs-single"],
  force: ["next.data.recipe.replace-an-existing-report", "next.data.recipe.allow-the-new-multiqc-report-to"],
  format: ["next.data.recipe.output-format", "next.data.recipe.choose-the-file-format-for-the"],
  formats: ["next.data.recipe.output-formats", "next.data.recipe.choose-whether-to-save-aligned-reads"],
  fraction: ["next.data.recipe.fraction-to-keep", "next.data.recipe.enter-a-fraction-between-and-such"],
  gene: ["next.data.recipe.gene-symbol", "next.data.recipe.enter-a-gene-symbol-such-as"],
  gene_file: ["next.data.recipe.gene-list-file", "next.data.recipe.choose-a-file-containing-the-gene"],
  gene_list: ["next.data.recipe.gene-list", "next.data.recipe.choose-a-built-in-acmg-list"],
  genes: ["next.data.recipe.gene-symbols", "next.data.recipe.enter-the-genes-to-include"],
  gerp_file: ["next.data.recipe.local-gerp-data", "next.data.recipe.choose-a-gerp-conservation-bigwig-for"],
  gnomad_file: ["next.data.recipe.local-gnomad-data", "next.data.recipe.choose-a-local-gnomad-sites-vcf"],
  gnomad_lr_file: ["next.data.recipe.long-read-frequency-data", "next.data.recipe.choose-the-local-gnomad-long-read"],
  gnomad_sv_file: [
    "next.data.recipe.structural-variant-frequency-data",
    "next.data.recipe.choose-a-local-gnomad-structural-variant",
  ],
  gpu: ["next.data.recipe.use-the-gpu", "next.data.recipe.check-inputs-to-see-whether-the"],
  gvcf: ["next.data.recipe.matching-gvcf", "next.data.recipe.reference-blocks-can-show-which-positions"],
  haplotag: ["next.data.recipe.also-export-haplotype-tagged-reads", "next.data.recipe.save-a-separate-bam-or-cram"],
  haplotype: ["next.data.recipe.apply-alleles", "next.data.recipe.use-iupac-letters-for-mixed-bases"],
  hla_index: ["next.data.recipe.local-hla-index", "next.data.recipe.choose-a-t1k-allele-index-or"],
  hydroxymethyl: ["next.data.recipe.include-hydroxymethylation", "next.data.recipe.also-report-hmc-from-a-compatible"],
  input: ["next.data.recipe.input-file", "next.data.recipe.choose-the-local-source-this-recipe"],
  inputs: ["next.data.recipe.input-files", "next.data.recipe.add-each-local-source-you-want"],
  library: ["next.data.recipe.read-group-library-name", "next.data.recipe.set-the-library-name-in-the"],
  list_revisions: [
    "next.data.recipe.list-possible-chip-revisions",
    "next.data.recipe.show-the-chip-releases-and-templates",
  ],
  loci: ["next.data.recipe.repeat-loci", "next.data.recipe.limit-the-run-to-selected-catalog"],
  manifest: ["next.data.recipe.checksum-manifest", "next.data.recipe.choose-the-saved-sha256sums-file-to"],
  mask: ["next.data.recipe.mask-intervals-with-n", "next.data.recipe.replace-the-bases-in-these-bed"],
  max_af: [
    "next.data.recipe.frequency-cutoff-for-a-rare-variant",
    "next.data.recipe.also-write-variants-rarer-than-this",
  ],
  max_distance: ["next.data.recipe.maximum-breakpoint-distance", "next.data.recipe.an-insertion-must-be-within-this"],
  min_depth: ["next.data.recipe.minimum-depth", "next.data.recipe.when-using-bam-or-cram-require"],
  min_dp: ["next.data.recipe.minimum-read-depth", "next.data.recipe.leave-a-marker-blank-when-it"],
  min_fraction: [
    "next.data.recipe.minimum-supporting-read-fraction",
    "next.data.recipe.the-fraction-of-spanning-reads-that",
  ],
  min_gp: [
    "next.data.recipe.minimum-genotype-probability",
    "next.data.recipe.leave-imputed-genotypes-below-this-probability",
  ],
  min_gq: ["next.data.recipe.minimum-genotype-quality", "next.data.recipe.leave-low-confidence-genotypes-blank"],
  min_info: ["next.data.recipe.minimum-cohort-imputation-quality", "next.data.recipe.use-only-for-a-multi-sample"],
  min_match: ["next.data.recipe.minimum-matched-fraction", "next.data.recipe.enter-a-fraction-from-to-below"],
  min_overlap: ["next.data.recipe.minimum-interval-overlap", "next.data.recipe.both-intervals-must-meet-this-overlap"],
  min_reads: ["next.data.recipe.minimum-supporting-reads", "next.data.recipe.require-at-least-this-many-supporting"],
  min_score: ["next.data.recipe.score-cutoff-for-an-extra-variant", "next.data.recipe.also-write-the-calls-at-or"],
  min_size_similarity: [
    "next.data.recipe.minimum-size-similarity",
    "next.data.recipe.require-this-size-similarity-when-matching",
  ],
  mode: ["next.data.recipe.inheritance-pattern", "next.data.recipe.choose-which-inheritance-patterns-to-look"],
  model: ["next.data.recipe.model", "next.data.recipe.use-a-local-model-for-the"],
  modified_bases: ["next.data.recipe.modified-bases", "next.data.recipe.choose-which-base-modifications-to-detect"],
  mother_sample: ["next.data.recipe.mother-s-vcf-sample"],
  multiqc: [
    "next.data.recipe.also-build-a-multiqc-report",
    "next.data.recipe.combine-reports-for-both-reads-replacing",
  ],
  output: ["next.data.recipe.save-as", "next.data.recipe.choose-a-separate-output-file-or"],
  outside_call: ["next.data.recipe.existing-gene-calls", "next.data.recipe.add-compatible-calls-from-a-separate"],
  pad_kb: ["next.data.recipe.padding-around-targets-kb", "next.data.recipe.expand-each-side-of-the-target"],
  panel: ["next.data.recipe.panel", "next.data.recipe.choose-a-wgs-extract-panel-file"],
  paths: ["next.data.recipe.files-to-include", "next.data.recipe.choose-files-or-folders-files-inside"],
  ped: ["next.data.recipe.pedigree-file", "next.data.recipe.optionally-compare-the-estimates-with-known"],
  pgs_id: ["next.data.recipe.pgs-catalog-id", "next.data.recipe.enter-one-id-such-as-pgs000018"],
  pgs_ids: ["next.data.recipe.pgs-catalog-ids", "next.data.recipe.enter-one-score-id-per-line"],
  pharmgkb_file: ["next.data.recipe.local-pharmgkb-data", "next.data.recipe.choose-a-local-pharmgkb-variant-or"],
  phaser: ["next.data.recipe.phasing-tool", "next.data.recipe.longphase-is-for-nanopore-and-pacbio"],
  phylop_file: ["next.data.recipe.local-phylop-data", "next.data.recipe.choose-a-phylop-bigwig-table-or"],
  platform: ["next.data.recipe.sequencing-platform", "next.data.recipe.choose-the-platform-that-generated-these"],
  ploidy: ["next.data.recipe.baseline-copies", "next.data.recipe.enter-the-expected-number-of-copies"],
  poz: ["next.data.recipe.restrict-reads-to-bundled-y-marker", "next.data.recipe.use-only-y-reads-overlapping-the"],
  presets: ["next.data.recipe.gene-list-presets", "next.data.recipe.add-genes-from-one-or-more"],
  proband_sample: ["next.data.recipe.child-s-vcf-sample"],
  proband_sex: ["next.data.recipe.child-s-sex-for-ploidy", "next.data.recipe.when-calling-from-reads-this-sets"],
  public_key: ["next.data.recipe.trusted-public-key", "next.data.recipe.choose-the-signer-s-openssh-public"],
  qc_min_depth: ["next.data.recipe.warn-below-this-depth", "next.data.recipe.use-zero-to-turn-off-the"],
  r1: ["next.data.recipe.read", "next.data.recipe.choose-the-first-fastq-file"],
  r2: ["next.data.recipe.read-2", "next.data.recipe.for-paired-reads-choose-the-matching"],
  research_acmg: [
    "next.data.recipe.i-understand-this-is-for-research",
    "next.data.recipe.required-before-checking-inputs",
  ],
  research_panel: [
    "next.data.recipe.i-understand-this-is-a-research",
    "next.data.recipe.the-audit-describes-research-evidence-and",
  ],
  revel_file: ["next.data.recipe.local-revel-data", "next.data.recipe.choose-a-local-revel-tsv-or"],
  sample: ["next.data.recipe.sample-name", "next.data.recipe.for-a-multi-sample-variant-file"],
  scatter: ["next.data.recipe.scatter-ultima-flow-mode-calling", "next.data.recipe.opt-in-to-parallel-intervals-for"],
  scoring_file: ["next.data.recipe.local-scoring-file", "next.data.recipe.choose-a-scoring-tsv-or-tsv"],
  se: ["next.data.recipe.unpaired-fastq-file-name", "next.data.recipe.name-the-output-file-for-reads"],
  sex: ["next.data.recipe.sex-for-ploidy", "next.data.recipe.set-the-sample-fact-for-this"],
  signature: ["next.data.recipe.signature-file", "next.data.recipe.choose-the-saved-signature-by-default"],
  sites: ["next.data.recipe.marker-panel", "next.data.recipe.choose-a-marker-vcf-for-this"],
  skip_calling: ["next.data.recipe.skip-variant-calling", "next.data.recipe.without-existing-variant-files-run-the"],
  species: ["next.data.recipe.species", "next.data.recipe.choose-the-species-whose-reference-should"],
  spliceai_file: ["next.data.recipe.local-spliceai-data", "next.data.recipe.choose-a-local-spliceai-vcf-for"],
  strand_ambiguous: ["next.data.recipe.a-t-and-c-g-markers", "next.data.recipe.the-strand-of-these-markers-cannot"],
  svd_prefix: ["next.data.recipe.local-marker-model", "next.data.recipe.choose-a-custom-verifybamid2-resource-prefix"],
  table_format: ["next.data.recipe.table-format", "next.data.recipe.choose-a-plain-text-tsv-or"],
  tandem_repeats: ["next.data.recipe.tandem-repeat-intervals-bed", "next.data.recipe.add-a-local-tandem-repeat-bed"],
  target: ["next.data.recipe.chromosomes", "next.data.recipe.choose-the-chromosome-set-to-extract"],
  to_table: [
    "next.data.recipe.also-export-a-searchable-variant-table",
    "next.data.recipe.save-both-a-variant-table-and",
  ],
  tree: ["next.data.recipe.reference-tree", "next.data.recipe.choose-the-tree-used-to-name"],
  uncalled: ["next.data.recipe.uncalled-positions", "next.data.recipe.choose-how-to-show-missing-calls"],
  vcf_input: ["next.data.recipe.variant-file", "next.data.recipe.choose-a-local-variant-file-if"],
  vcf_inputs: ["next.data.recipe.existing-variant-files", "next.data.recipe.use-existing-calls-instead-of-calling"],
  with_bins: ["next.data.recipe.depth-bands", "next.data.recipe.show-how-many-non-n-bases"],
  workspace: ["next.data.recipe.sample-workspace", "next.data.recipe.choose-the-folder-holding-this-sample"],
  ybrowse: ["next.data.recipe.call-ybrowse-targets-only", "next.data.recipe.use-the-installed-ybrowse-snp-targets"],
  father_sample: ["next.data.recipe.father-s-vcf-sample"],
};

const lineageBuild: FieldCopy = ["Reference build override", "Leave blank to use the detected build."];
const byOperation: Readonly<Record<string, Readonly<Record<string, FieldCopy>>>> = {
  "reads/align": {
    r1: ["next.data.recipe.read", "next.data.recipe.choose-the-first-fastq-or-a"],
  },
  "reads/merge": {
    sample: ["next.data.recipe.output-read-group-sample-sm", "next.data.recipe.use-this-sample-name-for-every"],
    inputs: ["next.data.recipe.input-files", "next.data.recipe.choose-two-or-more-coordinate-sorted"],
  },
  "bam/to-ubam": {
    sample: ["next.data.recipe.output-read-group-sample-sm", "next.data.recipe.set-the-sample-name-in-a"],
    input: ["next.data.recipe.input-file", "next.data.recipe.choose-an-aligned-bam-or-cram"],
  },
  "bam/unalign": {
    r1: ["next.data.recipe.read-fastq-filename", "next.data.recipe.a-bare-name-goes-in-the"],
    r2: ["next.data.recipe.read-fastq-filename-2", "next.data.recipe.a-bare-name-goes-in-the"],
  },
  "reads/basecall": {
    input: ["next.data.recipe.input-file", "next.data.recipe.choose-a-pod5-file-or-a"],
    model: ["next.data.recipe.basecalling-model", "next.data.recipe.choose-a-dorado-model-or-local"],
  },
  "info/calculate-coverage": {
    table_format: ["next.data.recipe.table-format", "next.data.recipe.choose-the-format-of-the-depth"],
  },
  "info/coverage-sample": {
    table_format: ["next.data.recipe.table-format", "next.data.recipe.choose-a-format-to-also-save"],
  },
  "info/chip": {
    detailed: [
      "next.data.recipe.include-detailed-file-facts",
      "next.data.recipe.summarize-calls-by-chromosome-and-save",
    ],
  },
  "lineage/y": { build: lineageBuild },
  "lineage/y-str": { build: lineageBuild },
  "methylation/pileup": {
    input: ["next.data.recipe.input-file", "next.data.recipe.choose-a-coordinate-sorted-indexed-bam"],
    context: ["next.data.recipe.target-cytosines", "next.data.recipe.choose-cpg-sites-or-all-cytosines"],
    table_format: ["next.data.recipe.table-format", "next.data.recipe.parquet-also-saves-the-individual-sites"],
  },
  microarray: {
    table_format: ["next.data.recipe.table-format", "next.data.recipe.choose-a-format-to-also-save-2"],
  },
  "qc/multiqc": {
    input: ["next.data.recipe.report-manifest-or-folder", "next.data.recipe.choose-a-report-or-result-manifest"],
  },
  "qc/multiqc-metrics": {
    input: ["next.data.recipe.result-manifest-or-folder", "next.data.recipe.choose-a-result-manifest-or-a"],
  },
  "raw/from-fasta": {
    sample: ["next.data.recipe.output-vcf-sample-name", "next.data.recipe.name-the-genotype-column-written-to"],
  },
  "raw/info": {
    detailed: ["next.data.recipe.include-detailed-file-facts", "next.data.recipe.raw-info-detailed-help"],
    verify_md5: ["next.data.recipe.raw-info-verify-md5", "next.data.recipe.raw-info-verify-md5-help"],
  },
  "raw/compare": {
    input: ["next.data.recipe.raw-compare-input", "next.data.recipe.raw-compare-input-help"],
    input2: ["next.data.recipe.raw-compare-input2", "next.data.recipe.raw-compare-input2-help"],
  },
  "raw/phase": {
    input: ["next.data.recipe.child", "next.data.recipe.raw-phase-child-help"],
    mother: ["next.data.recipe.mother", "next.data.recipe.raw-phase-mother-help"],
    father: ["next.data.recipe.father", "next.data.recipe.raw-phase-father-help"],
  },
  "ref/index": { ref: ["next.data.recipe.reference-fasta", "next.data.recipe.choose-the-fasta-file-to-index"] },
  "sample/set": {
    sex: ["next.data.recipe.sample-sex", "next.data.recipe.set-this-fact-for-the-sample"],
  },
  "sample/unset": {
    sex: ["next.data.recipe.clear-the-saved-sex-override", "next.data.recipe.remove-the-saved-sex-without-changing"],
    platform: [
      "next.data.recipe.clear-the-saved-sequencing-platform-override",
      "next.data.recipe.remove-the-saved-platform-without-changing",
    ],
  },
  "health/pgs": {
    input: ["next.data.recipe.input-file", "next.data.recipe.choose-a-vcf-or-gvcf-if"],
    build: ["next.data.recipe.reference-build", "next.data.recipe.the-build-of-the-variant-file"],
  },
  "vcf/chain-annotate": {
    table_format: ["next.data.recipe.table-format", "next.data.recipe.choose-the-format-used-when-you"],
  },
  "vcf/impute": {
    vcf_input: ["next.data.recipe.genotype-vcf", "next.data.recipe.use-a-genotype-only-vcf-such"],
  },
  "vcf/phase": { vcf_input: ["next.data.recipe.variant-file", "next.data.recipe.choose-calls-to-phase-together-with"] },
  "vcf/trio": {
    proband: ["next.data.recipe.child", "next.data.recipe.choose-the-child-s-vcf-or"],
    mother: ["next.data.recipe.mother", "next.data.recipe.choose-the-mother-s-file-use"],
    father: ["next.data.recipe.father", "next.data.recipe.choose-the-father-s-file-use"],
  },
  "vep/run": {
    input: ["next.data.recipe.input-file", "next.data.recipe.choose-variants-aligned-reads-or-a"],
  },
};

export function withRecipeCopy(row: RecipeField, op?: string): RecipeField {
  const [label, help] = (op && byOperation[op]?.[row.name]) || copy[row.name] || [];
  return { ...row, label: row.label ?? localizedCopy(label), help: row.help ?? localizedCopy(help) };
}

const choiceLabels: Readonly<Record<string, string>> = {
  auto: "next.data.recipe.automatic",
  bam: "next.data.recipe.bam",
  cram: "next.data.recipe.cram",
  fasta: "next.data.recipe.fasta",
  fastq: "next.data.recipe.fastq",
  vcf: "next.data.recipe.vcf",
  tsv: "next.data.recipe.tsv",
  parquet: "next.data.recipe.parquet",
  json: "next.data.recipe.json",
  hg19: "next.data.recipe.grch37",
  hg38: "next.data.recipe.grch38",
  t2t: "next.data.recipe.t2t-chm13",
  delly: "next.data.recipe.delly",
  sniffles: "next.data.recipe.sniffles",
  whatshap: "next.data.recipe.whatshap",
  longphase: "next.data.recipe.longphase",
  expansionhunter: "next.data.recipe.expansionhunter",
  strkit: "next.data.recipe.strkit",
  ont: "next.data.recipe.nanopore",
  pacbio: "next.data.recipe.pacbio",
  illumina: "next.data.recipe.illumina",
  ultima: "next.data.recipe.ultima",
  dnbseq: "next.data.recipe.dnbseq",
  "no-call": "next.data.recipe.leave-blank",
  "clinvar-plp": "next.data.recipe.clinvar-pathogenic-or-likely-pathogenic",
  "acmg-plp": "next.data.recipe.acmg-pathogenic-or-likely-pathogenic",
  "rare-damaging": "next.data.recipe.rare-predicted-damaging-variants",
};

export function choiceLabel(value: string) {
  if (Object.hasOwn(choiceLabels, value)) return localizedCopy(choiceLabels[value]);
  if (/^[a-z][a-z]+$/.test(value)) return value[0].toUpperCase() + value.slice(1);
  return value;
}
