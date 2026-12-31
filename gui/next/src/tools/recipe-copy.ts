import type { RecipeField } from "./recipe-types.ts";
import { localizedCopy, message } from "../locale.ts";
import { extraFieldLabels } from "./field-labels.ts";
import { operationRefinements, perOperationCopy, type FieldCopy } from "./operation-field-copy.ts";
export { choiceLabel, choiceLabels, hasChoiceLabel, type ChoiceLabelContext } from "./choice-labels.ts";

// Field-only copy for names that mean the same in every operation that uses them.
const copy: Readonly<Record<string, FieldCopy>> = {
  aadr_sample_id: ["next.data.field.aadr-sample-id", "next.data.field.aadr-sample-id-help"],
  aadr_sex: ["next.data.field.aadr-sex", "next.data.field.aadr-sex-help"],
  absent_to_ref: ["next.data.field.absent-to-ref", "next.data.field.absent-to-ref-help"],
  af_build: ["next.data.field.af-build", "next.data.field.af-build-help"],
  af_file: ["next.data.field.af-file", "next.data.field.af-file-help"],
  af_release: ["next.data.field.af-release", "next.data.field.af-release-help"],
  af_tag: ["next.data.field.af-tag", "next.data.field.af-tag-help"],
  after: ["next.data.field.after", "next.data.field.after-help"],
  alignment_reference: ["next.data.field.alignment-reference", "next.data.field.alignment-reference-help"],
  allow_unverified_build: ["next.data.field.allow-unverified-build", "next.data.field.allow-unverified-build-help"],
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
  assume_reference: ["next.data.field.assume-reference", "next.data.field.assume-reference-help"],
  atomize: ["next.data.field.atomize", "next.data.field.atomize-help"],
  attach_rg: [
    "next.data.recipe.name-read-groups-after-their-files",
    "next.data.recipe.rename-read-groups-even-when-the",
  ],
  baq: ["next.data.field.baq", "next.data.field.baq-help"],
  base_majority: ["next.data.field.base-majority", "next.data.field.base-majority-help"],
  batch_size: ["next.data.field.batch-size", "next.data.field.batch-size-help"],
  before: ["next.data.field.before", "next.data.field.before-help"],
  binary: ["next.data.field.binary", "next.data.field.binary-help"],
  bootstrap: ["next.data.recipe.resampling-runs", "next.data.recipe.used-to-estimate-intervals-enter-zero"],
  by: ["next.data.recipe.target-regions-bed", "next.data.recipe.measure-coverage-per-bed-interval-instead"],
  cache: ["next.data.recipe.save-inspection-metrics", "next.data.recipe.save-these-metrics-so-later-inspections"],
  cadd_file: ["next.data.recipe.local-cadd-data", "next.data.recipe.choose-the-whole-genome-cadd-score"],
  cadd_indel_file: [
    "next.data.recipe.local-cadd-data-for-indels",
    "next.data.recipe.choose-the-separate-cadd-table-for",
  ],
  call_reasons: ["next.data.recipe.explain-blanks", "next.data.recipe.also-write-a-separate-table-describing"],
  caller: ["next.data.recipe.caller", "next.data.recipe.choose-a-caller-supported-by-the"],
  callset: ["next.data.field.callset", "next.data.field.callset-help"],
  catalog: ["next.data.recipe.repeat-catalog", "next.data.recipe.choose-a-local-file-that-describes"],
  catalog_format: ["next.data.recipe.catalog-format", "next.data.recipe.choose-how-to-read-a-bed"],
  ccs: ["next.data.field.ccs", "next.data.field.ccs-help"],
  chunk_size: ["next.data.field.chunk-size", "next.data.field.chunk-size-help"],
  clinvar_file: ["next.data.recipe.local-clinvar-data", "next.data.recipe.leave-blank-to-use-the-matching"],
  cols: ["next.data.recipe.columns-to-copy", "next.data.recipe.for-a-tabular-source-specify-which"],
  combine_strands: ["next.data.recipe.combine-both-cpg-strands", "next.data.recipe.sum-each-cpg-into-one-row"],
  compress: ["next.data.recipe.compress-the-fasta", "next.data.recipe.write-a-compressed-indexed-consensus-fasta"],
  confidence_depth: ["next.data.field.confidence-depth", "next.data.field.confidence-depth-help"],
  confidence_gq: ["next.data.field.confidence-gq", "next.data.field.confidence-gq-help"],
  confident_bed: ["next.data.field.confident-bed", "next.data.field.confident-bed-help"],
  contamination: ["next.data.recipe.check-for-contamination", "next.data.recipe.also-run-haplocheck-a-variant-file"],
  closest: ["next.data.recipe.closest-published-mitogenomes", "next.data.recipe.closest-published-mitogenomes-help"],
  control_pool: ["next.data.field.control-pool", "next.data.field.control-pool-help"],
  cram: ["next.data.recipe.write-cram", "next.data.recipe.write-cram-instead-of-bam-keep"],
  cursor: ["next.data.field.cursor", "next.data.field.cursor-help"],
  dense_suffix_array: ["next.data.field.dense-suffix-array", "next.data.field.dense-suffix-array-help"],
  detailed: [
    "next.data.recipe.include-detailed-file-facts",
    "next.data.recipe.inspect-file-contents-and-indexes-rather",
  ],
  device: ["next.data.recipe.compute-device", "next.data.recipe.choose-the-cpu-or-a-supported"],
  direct_cram31: ["next.data.field.direct-cram31", "next.data.field.direct-cram31-help"],
  directory: ["next.data.recipe.sample-folder", "next.data.recipe.scan-this-folder-and-its-subfolders"],
  downstream: ["next.data.field.downstream", "next.data.field.downstream-help"],
  emit_nocall_blocks: [
    "next.data.recipe.write-no-call-blocks",
    "next.data.recipe.record-unread-stretches-explicitly-in-the",
  ],
  emit_partition_vcfs: ["next.data.field.emit-partition-vcfs", "next.data.field.emit-partition-vcfs-help"],
  emit_raw: ["next.data.field.emit-raw", "next.data.field.emit-raw-help"],
  emit_variants: ["next.data.field.emit-variants", "next.data.field.emit-variants-help"],
  emit_vcf: ["next.data.field.emit-vcf", "next.data.field.emit-vcf-help"],
  exclude: ["next.data.field.exclude", "next.data.field.exclude-help"],
  exclude_near_gaps: [
    "next.data.recipe.skip-calls-near-reference-gaps",
    "next.data.recipe.skip-variants-in-or-near-gaps",
  ],
  exons: ["next.data.recipe.exon-model-tsv-path", "next.data.recipe.choose-a-tsv-path-to-override"],
  export: ["next.data.recipe.findings-to-export", "next.data.recipe.also-write-the-gene-s-variants"],
  expr: ["next.data.recipe.include-expression", "next.data.recipe.keep-calls-that-match-a-bcftools"],
  fastq: ["next.data.recipe.also-write-fastq", "next.data.recipe.also-write-unmapped-read-pairs-single"],
  father_sample: ["next.data.recipe.father-s-vcf-sample"],
  flag_interstitial_mb: ["next.data.field.flag-interstitial-mb", "next.data.field.flag-interstitial-mb-help"],
  flag_terminal_mb: ["next.data.field.flag-terminal-mb", "next.data.field.flag-terminal-mb-help"],
  format: ["next.data.recipe.output-format", "next.data.recipe.choose-the-file-format-for-the"],
  fraction: ["next.data.recipe.fraction-to-keep", "next.data.recipe.enter-a-fraction-between-and-such"],
  gene: ["next.data.recipe.gene-symbol", "next.data.recipe.enter-a-gene-symbol-such-as"],
  gene_file: ["next.data.recipe.gene-list-file", "next.data.recipe.choose-a-file-containing-the-gene"],
  gene_list: ["next.data.recipe.gene-list", "next.data.recipe.choose-a-built-in-acmg-list"],
  gerp_file: ["next.data.recipe.local-gerp-data", "next.data.recipe.choose-a-gerp-conservation-bigwig-for"],
  gff3: ["next.data.field.gff3", "next.data.field.gff3-help"],
  gnomad_file: ["next.data.recipe.local-gnomad-data", "next.data.recipe.choose-a-local-gnomad-sites-vcf"],
  gnomad_lr_file: ["next.data.recipe.long-read-frequency-data", "next.data.recipe.choose-the-local-gnomad-long-read"],
  gnomad_sv_file: [
    "next.data.recipe.structural-variant-frequency-data",
    "next.data.recipe.choose-a-local-gnomad-structural-variant",
  ],
  gvcf: ["next.data.recipe.matching-gvcf", "next.data.recipe.reference-blocks-can-show-which-positions"],
  haplotag: ["next.data.recipe.also-export-haplotype-tagged-reads", "next.data.recipe.save-a-separate-bam-or-cram"],
  haplotype: ["next.data.recipe.apply-alleles", "next.data.recipe.use-iupac-letters-for-mixed-bases"],
  het_policy: ["next.data.field.het-policy", "next.data.field.het-policy-help"],
  hla_index: ["next.data.recipe.local-hla-index", "next.data.recipe.choose-a-t1k-allele-index-or"],
  imprinted_regions: ["next.data.field.imprinted-regions", "next.data.field.imprinted-regions-help"],
  include: ["next.data.field.include", "next.data.field.include-help"],
  include_filtered: ["next.data.field.include-filtered", "next.data.field.include-filtered-help"],
  input: ["next.data.recipe.input-file", "next.data.recipe.choose-the-local-source-this-recipe"],
  input_ref: ["next.data.field.input-ref", "next.data.field.input-ref-help"],
  inputs: ["next.data.recipe.input-files", "next.data.recipe.add-each-local-source-you-want"],
  variants: ["next.data.recipe.small-variant-output", "next.data.recipe.bcftools-variant-type-help"],
  keep_fastq: ["next.data.field.keep-fastq", "next.data.field.keep-fastq-help"],
  library: ["next.data.recipe.read-group-library-name", "next.data.recipe.set-the-library-name-in-the"],
  limit: ["next.data.field.limit", "next.data.field.limit-help"],
  list_revisions: [
    "next.data.recipe.list-possible-chip-revisions",
    "next.data.recipe.show-the-chip-releases-and-templates",
  ],
  literal_region: ["next.data.field.literal-region", "next.data.field.literal-region-help"],
  loci: ["next.data.recipe.repeat-loci", "next.data.recipe.limit-the-run-to-selected-catalog"],
  locus: ["next.data.field.locus", "next.data.field.locus-help"],
  manifest: ["next.data.recipe.checksum-manifest", "next.data.recipe.choose-the-saved-sha256sums-file-to"],
  map: ["next.data.field.map", "next.data.field.map-help"],
  mask: ["next.data.recipe.mask-intervals-with-n", "next.data.recipe.replace-the-bases-in-these-bed"],
  max_af: [
    "next.data.recipe.frequency-cutoff-for-a-rare-variant",
    "next.data.recipe.also-write-variants-rarer-than-this",
  ],
  max_distance: ["next.data.recipe.maximum-breakpoint-distance", "next.data.recipe.an-insertion-must-be-within-this"],
  merge_original: ["next.data.field.merge-original", "next.data.field.merge-original-help"],
  min_cm: ["next.data.field.min-cm", "next.data.field.min-cm-help"],
  min_cpgs: ["next.data.field.min-cpgs", "next.data.field.min-cpgs-help"],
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
  metrics_only: ["next.data.field.metrics-only", "next.data.field.metrics-only-help"],
  min_overlap: ["next.data.recipe.minimum-interval-overlap", "next.data.recipe.both-intervals-must-meet-this-overlap"],
  min_reads: ["next.data.recipe.minimum-supporting-reads", "next.data.recipe.require-at-least-this-many-supporting"],
  min_size_similarity: [
    "next.data.recipe.minimum-size-similarity",
    "next.data.recipe.require-this-size-similarity-when-matching",
  ],
  min_valid_calls: ["next.data.field.min-valid-calls", "next.data.field.min-valid-calls-help"],
  modified_bases: ["next.data.recipe.modified-bases", "next.data.recipe.choose-which-base-modifications-to-detect"],
  mother_sample: ["next.data.recipe.mother-s-vcf-sample"],
  multiqc: [
    "next.data.recipe.also-build-a-multiqc-report",
    "next.data.recipe.combine-reports-for-both-reads-replacing",
  ],
  native_aligners: ["next.data.field.native-aligners", "next.data.field.native-aligners-help"],
  new_copy: ["next.data.field.new-copy", "next.data.field.new-copy-help"],
  no_gpu_memory_check: ["next.data.field.no-gpu-memory-check", "next.data.field.no-gpu-memory-check-help"],
  no_preflight: ["next.data.field.no-preflight", "next.data.field.no-preflight-help"],
  no_ref_inference: ["next.data.field.no-ref-inference", "next.data.field.no-ref-inference-help"],
  online: ["next.data.field.online", "next.data.field.online-help"],
  output: ["next.data.recipe.save-as", "next.data.recipe.choose-a-separate-output-file-or"],
  outside_call: ["next.data.recipe.existing-gene-calls", "next.data.recipe.add-compatible-calls-from-a-separate"],
  pad_kb: ["next.data.recipe.padding-around-targets-kb", "next.data.recipe.expand-each-side-of-the-target"],
  paint: ["next.data.field.paint", "next.data.field.paint-help"],
  pairs: ["next.data.field.pairs", "next.data.field.pairs-help"],
  partition_hp: ["next.data.field.partition-hp", "next.data.field.partition-hp-help"],
  paths: ["next.data.recipe.files-to-include", "next.data.recipe.choose-files-or-folders-files-inside"],
  ped: ["next.data.recipe.pedigree-file", "next.data.recipe.optionally-compare-the-estimates-with-known"],
  pgs_id: ["next.data.recipe.pgs-catalog-id", "next.data.recipe.enter-one-id-such-as-pgs000018"],
  pgs_ids: ["next.data.recipe.pgs-catalog-ids", "next.data.recipe.enter-one-score-id-per-line"],
  pgx_context: ["next.data.field.pgx-context", "next.data.field.pgx-context-help"],
  pharmgkb_file: ["next.data.recipe.local-pharmgkb-data", "next.data.recipe.choose-a-local-pharmgkb-variant-or"],
  phase_blocks: ["next.data.field.phase-blocks", "next.data.field.phase-blocks-help"],
  phaser: ["next.data.recipe.phasing-tool", "next.data.recipe.longphase-is-for-nanopore-and-pacbio"],
  phylop_file: ["next.data.recipe.local-phylop-data", "next.data.recipe.choose-a-phylop-bigwig-table-or"],
  plink2_check: ["next.data.field.plink2-check", "next.data.field.plink2-check-help"],
  poz: ["next.data.recipe.restrict-reads-to-bundled-y-marker", "next.data.recipe.use-only-y-reads-overlapping-the"],
  prefer_native_gpu: ["next.data.field.prefer-native-gpu", "next.data.field.prefer-native-gpu-help"],
  presets: ["next.data.recipe.gene-list-presets", "next.data.recipe.add-genes-from-one-or-more"],
  proband_sample: ["next.data.recipe.child-s-vcf-sample"],
  proband_sex: ["next.data.recipe.child-s-sex-for-ploidy", "next.data.recipe.when-calling-from-reads-this-sets"],
  public_key: ["next.data.recipe.trusted-public-key", "next.data.recipe.choose-the-signer-s-openssh-public"],
  qc_min_depth: ["next.data.recipe.warn-below-this-depth", "next.data.recipe.use-zero-to-turn-off-the"],
  quirks: ["next.data.field.quirks", "next.data.field.quirks-help"],
  raw_input: ["next.data.field.raw-input", "next.data.field.raw-input-help"],
  read_ids: ["next.data.field.read-ids", "next.data.field.read-ids-help"],
  reference_code: ["next.data.field.reference-code", "next.data.field.reference-code-help"],
  regions: ["next.data.field.regions", "next.data.field.regions-help"],
  regions_bed: ["next.data.recipe.target-regions-bed", "next.data.field.regions-bed-help"],
  report: ["next.data.field.report", "next.data.field.report-help"],
  research_acmg: [
    "next.data.recipe.i-understand-this-is-for-research",
    "next.data.recipe.required-before-checking-inputs",
  ],
  research_panel: [
    "next.data.recipe.i-understand-this-is-a-research",
    "next.data.recipe.the-audit-describes-research-evidence-and",
  ],
  resolve_rsids: ["next.data.field.resolve-rsids", "next.data.field.resolve-rsids-help"],
  results: ["next.data.field.results", "next.data.field.results-help"],
  revel_file: ["next.data.recipe.local-revel-data", "next.data.recipe.choose-a-local-revel-tsv-or"],
  rsid: ["next.data.field.rsid", "next.data.field.rsid-help"],
  scatter: ["next.data.recipe.scatter-ultima-flow-mode-calling", "next.data.recipe.opt-in-to-parallel-intervals-for"],
  scoring_file: ["next.data.recipe.local-scoring-file", "next.data.recipe.choose-a-scoring-tsv-or-tsv"],
  se: ["next.data.recipe.unpaired-fastq-file-name", "next.data.recipe.name-the-output-file-for-reads"],
  signature: ["next.data.recipe.signature-file", "next.data.recipe.choose-the-saved-signature-by-default"],
  skip_calling: ["next.data.recipe.skip-variant-calling", "next.data.recipe.without-existing-variant-files-run-the"],
  spliceai_file: ["next.data.recipe.local-spliceai-data", "next.data.recipe.choose-a-local-spliceai-vcf-for"],
  strand_ambiguous: ["next.data.recipe.a-t-and-c-g-markers", "next.data.recipe.the-strand-of-these-markers-cannot"],
  svd_prefix: ["next.data.recipe.local-marker-model", "next.data.recipe.choose-a-custom-verifybamid2-resource-prefix"],
  table_format: ["next.data.recipe.table-format", "next.data.recipe.choose-a-plain-text-tsv-or"],
  tandem_repeats: ["next.data.recipe.tandem-repeat-intervals-bed", "next.data.recipe.add-a-local-tandem-repeat-bed"],
  segment_block_size: ["next.data.field.segments-block-size", "next.data.field.relate-segment-block-size-help"],
  segments: ["next.data.field.relate-segments", "next.data.field.relate-segments-help"],
  segment_sites: ["next.data.field.relate-segment-sites", "next.data.field.relate-segment-sites-help"],
  to_table: [
    "next.data.recipe.also-export-a-searchable-variant-table",
    "next.data.recipe.save-both-a-variant-table-and",
  ],
  touch: ["next.data.field.touch", "next.data.field.touch-help"],
  tree: ["next.data.recipe.reference-tree", "next.data.recipe.choose-the-tree-used-to-name"],
  tree_file: ["next.data.field.tree-file", "next.data.field.tree-file-help"],
  uncalled: ["next.data.recipe.uncalled-positions", "next.data.recipe.choose-how-to-show-missing-calls"],
  upstream: ["next.data.field.upstream", "next.data.field.upstream-help"],
  vcf_inputs: ["next.data.recipe.existing-variant-files", "next.data.recipe.use-existing-calls-instead-of-calling"],
  with_bins: ["next.data.recipe.depth-bands", "next.data.recipe.show-how-many-non-n-bases"],
  workspace: ["next.data.recipe.sample-workspace", "next.data.recipe.choose-the-folder-holding-this-sample"],
  ybrowse: ["next.data.recipe.call-ybrowse-targets-only", "next.data.recipe.use-the-installed-ybrowse-snp-targets"],
};

function fieldCopy(name: string, op?: string): FieldCopy | undefined {
  if (Object.hasOwn(perOperationCopy, name)) {
    const byOp = perOperationCopy[name];
    return op && byOp && Object.hasOwn(byOp, op) ? byOp[op] : undefined;
  }
  const refinement = op && Object.hasOwn(operationRefinements, op) ? operationRefinements[op] : undefined;
  if (refinement && Object.hasOwn(refinement, name)) return refinement[name];
  return Object.hasOwn(copy, name) ? copy[name] : undefined;
}

function labelKey(name: string, op?: string): string | undefined {
  return fieldCopy(name, op)?.[0] ?? (Object.hasOwn(extraFieldLabels, name) ? extraFieldLabels[name] : undefined);
}

export function hasFieldLabel(name: string, op?: string): boolean {
  return labelKey(name, op) !== undefined;
}

export function fieldLabel(name: string, op?: string): string {
  const key = labelKey(name, op);
  return key ? localizedCopy(key) : message("next.tools.unknownField");
}

export function fieldHelp(name: string, op?: string): string | undefined {
  const key = fieldCopy(name, op)?.[1];
  return key ? localizedCopy(key) : undefined;
}

export function withRecipeCopy(row: RecipeField, op?: string): RecipeField {
  const [label, help] = fieldCopy(row.name, op) ?? [];
  return { ...row, label: row.label ?? localizedCopy(label), help: row.help ?? localizedCopy(help) };
}
