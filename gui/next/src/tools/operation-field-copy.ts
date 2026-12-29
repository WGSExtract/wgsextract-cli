// Operation-specific field copy, from the #2282 audit of field names that several operations use.
export type FieldCopy = readonly [label: string, help?: string];

const vcfSample: FieldCopy = ["next.data.recipe.sample-name", "next.data.recipe.for-a-multi-sample-variant-file"];
const readGroupSample: FieldCopy = [
  "next.data.recipe.output-read-group-sample-sm",
  "next.data.recipe.set-the-sample-name-in-a",
];
const variantFileOverride: FieldCopy = [
  "next.data.recipe.variant-file",
  "next.data.recipe.choose-a-local-variant-file-if",
];
const lineageBuild: FieldCopy = [
  "next.data.recipe.reference-build-override",
  "next.data.recipe.leave-blank-to-use-the-detected-build",
];
const onlyThisBuild: FieldCopy = ["next.data.field.download-build", "next.data.field.only-this-build-help"];
const inputBuild: FieldCopy = ["next.data.recipe.reference-build", "next.data.field.input-build-help"];
const yForce: FieldCopy = ["next.data.field.y-force", "next.data.field.y-force-help"];
const extraScoreFile: FieldCopy = [
  "next.data.recipe.score-cutoff-for-an-extra-variant",
  "next.data.recipe.also-write-the-calls-at-or",
];
const read1: FieldCopy = ["next.data.recipe.read", "next.data.recipe.choose-the-first-fastq-file"];
const read2: FieldCopy = ["next.data.recipe.read-2", "next.data.recipe.for-paired-reads-choose-the-matching"];
const researchPanel: FieldCopy = ["next.data.recipe.panel", "next.data.recipe.choose-a-wgs-extract-panel-file"];
const geneSymbols: FieldCopy = ["next.data.recipe.gene-symbols", "next.data.recipe.enter-the-genes-to-include"];
const callerGpu: FieldCopy = ["next.data.recipe.use-the-gpu", "next.data.recipe.check-inputs-to-see-whether-the"];
const ploidy: FieldCopy = ["next.data.field.ploidy", "next.data.field.ploidy-help"];
const geneMap: FieldCopy = ["next.data.recipe.gene-symbol", "next.data.field.gene-map-help"];
const grch37Or38Alignment: FieldCopy = ["next.data.recipe.input-file", "next.data.field.grch37-38-alignment-help"];
const svLongRead: FieldCopy = ["next.data.field.long-read-data", "next.data.field.sv-long-read-help"];
const readsPlatform: FieldCopy = [
  "next.data.recipe.sequencing-platform",
  "next.data.recipe.choose-the-platform-that-generated-these",
];

function forOps(ops: readonly string[], copy: FieldCopy): Record<string, FieldCopy> {
  return Object.fromEntries(ops.map((op) => [op, copy]));
}

// Field names whose meaning differs between operations. Every operation that uses one needs its own
// entry: these names never fall back to a field-only label or help.
export const perOperationCopy: Readonly<Record<string, Readonly<Record<string, FieldCopy>>>> = {
  aligner: {
    ...forOps(["reads/align", "reads/realign"], ["next.data.recipe.aligner"]),
    "ref/index": ["next.data.field.aligner-index", "next.data.field.aligner-index-help"],
  },
  alignment: {
    "health/pgx": ["next.data.recipe.matching-alignment", "next.data.recipe.use-an-indexed-bam-or-cram"],
    ...forOps(
      ["health/panel/audit", "vcf/site-evidence"],
      ["next.data.field.evidence-alignment", "next.data.field.evidence-alignment-help"]
    ),
    "reads/basecall": ["next.data.field.basecall-alignment", "next.data.field.basecall-alignment-help"],
  },
  bed: {
    ...forOps(["annotate/chain", "vcf/compare"], ["next.data.field.bed"]),
    ...forOps(["vcf/filter", "vcf/export"], ["next.data.field.bed", "next.data.field.filter-bed-help"]),
    "health/target-cnv": ["next.data.field.target-intervals-bed", "next.data.field.target-intervals-bed-help"],
    "data/get": ["next.data.field.regulatory-bed", "next.data.field.regulatory-bed-help"],
  },
  bins: {
    "qc/coverage": ["next.data.field.bins"],
    "reads/bin-quality": ["next.data.field.quality-bins", "next.data.field.quality-bins-help"],
  },
  build: {
    ...forOps(["ancestry/admixture", "ancestry/roh", "report/hirisplex-s", "lookup/variant"], inputBuild),
    "call/impute": ["next.data.field.raw-input-build", "next.data.field.raw-input-build-help"],
    ...forOps(
      ["health/panel/audit", "health/panel/check"],
      ["next.data.recipe.reference-build", "next.data.field.panel-build-help"]
    ),
    ...forOps(["lineage/y", "lineage/mt", "lineage/y-str"], lineageBuild),
    ...forOps(["data/get", "data/check", "data/remove"], onlyThisBuild),
    "health/panel/bed": ["next.data.recipe.reference-build", "next.data.recipe.choose-the-build-used-by-your"],
    "health/pgs": ["next.data.recipe.reference-build", "next.data.recipe.the-build-of-the-variant-file"],
    "lookup/gene": ["next.data.field.gene-annotation-build", "next.data.field.gene-annotation-build-help"],
    "lineage/y-private": ["next.data.recipe.reference-build", "next.data.field.y-private-build-help"],
    "methylation/regions": ["next.data.recipe.reference-build", "next.data.field.methylation-build-help"],
    "dev/fake-data": ["next.data.field.naming-build"],
  },
  chain: {
    "data/get": ["next.data.field.chain", "next.data.field.liftover-chain-help"],
    "consensus/apply": ["next.data.field.write-chain", "next.data.field.write-chain-help"],
  },
  chromosomes: {
    ...forOps(["data/get", "data/check", "data/remove"], ["next.data.recipe.chromosomes"]),
    "call/impute": ["next.data.recipe.chromosomes", "next.data.recipe.leave-blank-to-use-all-installed"],
  },
  engine: {
    ...forOps(
      ["annotate/vep", "data/get", "data/check", "data/remove"],
      ["next.data.recipe.engine", "next.data.recipe.the-matching-local-cache-must-use"]
    ),
    "qc/vcf": ["next.data.recipe.engine", "next.data.field.vcf-report-engine-help"],
    "lineage/y": ["next.data.field.y-scoring-engine", "next.data.field.y-scoring-engine-help"],
  },
  extra_vcf: {
    "vcf/merge": ["next.data.recipe.other-variant-files", "next.data.recipe.use-calls-from-the-same-sample"],
    "qc/vcf": ["next.data.recipe.other-variant-files", "next.data.field.variantqc-extra-help"],
  },
  force: {
    ...forOps(["lineage/y", "lineage/y-private", "lineage/y-str"], yForce),
    "library/examples/get": ["next.data.field.redownload", "next.data.field.redownload-help"],
    "qc/multiqc": ["next.data.recipe.replace-an-existing-report", "next.data.recipe.allow-the-new-multiqc-report-to"],
    "annotate/vep": ["next.data.field.rerun-existing-output"],
  },
  formats: {
    "reads/region": ["next.data.recipe.output-formats", "next.data.recipe.choose-whether-to-save-aligned-reads"],
    "microarray/make": ["next.data.recipe.output-formats", "next.data.field.microarray-formats-help"],
    "microarray/merge": ["next.data.field.export-formats", "next.data.field.export-formats-help"],
  },
  genes: {
    ...forOps(["health/callability", "health/panel/bed", "vcf/filter", "vcf/export"], geneSymbols),
    "health/paralogs": ["next.data.field.paraphase-loci", "next.data.field.paraphase-loci-help"],
  },
  gpu: {
    ...forOps(["call/small"], callerGpu),
    ...forOps(["reads/align", "reads/realign"], ["next.data.recipe.use-the-gpu", "next.data.field.align-gpu-help"]),
  },
  hydroxymethyl: {
    "methylation/pileup": [
      "next.data.recipe.include-hydroxymethylation",
      "next.data.recipe.also-report-hmc-from-a-compatible",
    ],
    "methylation/regions": ["next.data.recipe.include-hydroxymethylation", "next.data.field.regions-5hmc-help"],
  },
  long_read: {
    "call/cnv": ["next.data.field.long-read-data", "next.data.field.cnv-long-read-help"],
    ...forOps(["reads/align", "reads/realign"], ["next.data.field.long-read"]),
    ...forOps(["call/all", "call/sv"], svLongRead),
  },
  mimalloc: {
    "reads/convert": ["next.data.field.mimalloc", "next.data.field.mimalloc-help"],
    ...forOps(["call/small"], ["next.data.field.mimalloc-bcftools", "next.data.field.mimalloc-bcftools-help"]),
  },
  min_depth: {
    "qc/coverage": ["next.data.field.low-coverage-threshold", "next.data.field.low-coverage-threshold-help"],
    "lookup/gene": ["next.data.recipe.minimum-depth", "next.data.field.callable-depth-help"],
    "vcf/trio": ["next.data.recipe.minimum-depth", "next.data.recipe.when-using-bam-or-cram-require"],
  },
  min_dp: {
    "report/hirisplex-s": ["next.guided.hirisplex.minReads", "next.guided.hirisplex.minReadsHelp"],
    "microarray/make": ["next.data.recipe.minimum-read-depth", "next.data.recipe.leave-a-marker-blank-when-it"],
    ...forOps(
      ["consensus/cfasta", "consensus/hfasta"],
      ["next.data.recipe.minimum-read-depth", "next.data.field.unread-depth-help"]
    ),
  },
  min_score: {
    ...forOps(
      ["annotate/alphamissense", "annotate/cadd", "annotate/gerp", "annotate/phylop", "annotate/revel"],
      extraScoreFile
    ),
    "lineage/y": ["next.data.field.haplogroup-min-score", "next.data.field.haplogroup-min-score-help"],
  },
  mode: {
    "vcf/compare": ["next.data.field.comparison-mode", "next.data.field.comparison-mode-help"],
    "vcf/trio": ["next.data.recipe.inheritance-pattern", "next.data.recipe.choose-which-inheritance-patterns-to-look"],
  },
  model: {
    "reads/basecall": ["next.data.recipe.basecalling-model", "next.data.recipe.choose-a-dorado-model-or-local"],
    "call/small": ["next.data.recipe.model", "next.data.recipe.use-a-local-model-for-the"],
  },
  panel: {
    ...forOps(["health/callability", "health/panel/audit", "health/panel/check", "health/panel/bed"], researchPanel),
    "lineage/y-str": ["next.data.field.ystr-panel", "next.data.field.ystr-panel-help"],
  },
  platform: {
    ...forOps(["reads/align", "reads/realign"], readsPlatform),
    "reads/convert": ["next.data.recipe.sequencing-platform", "next.data.field.new-read-group-platform-help"],
    "library/facts/set": ["next.data.recipe.sequencing-platform", "next.data.field.sample-platform-help"],
    "library/facts/unset": [
      "next.data.recipe.clear-the-saved-sequencing-platform-override",
      "next.data.recipe.remove-the-saved-platform-without-changing",
    ],
  },
  ploidy: {
    ...forOps(["call/all", "call/small"], ploidy),
    "call/cnv": ["next.data.recipe.baseline-copies", "next.data.recipe.enter-the-expected-number-of-copies"],
    "annotate/vep": ["next.data.field.ploidy", "next.data.field.vep-ploidy-help"],
  },
  preset: {
    ...forOps(
      ["reads/align", "reads/realign"],
      ["next.data.field.alignment-preset", "next.data.field.alignment-preset-help"]
    ),
    "methylation/regions": ["next.data.field.region-set", "next.data.field.region-set-help"],
    "annotate/vep": ["next.data.field.annotation-preset", "next.data.field.annotation-preset-help"],
    "ref/index": ["next.data.field.reference-index-preset", "next.data.field.reference-index-preset-help"],
  },
  r1: {
    "library/set": read1,
    ...forOps(["reads/convert", "qc/fastp", "reads/archive"], read1),
    "reads/align": ["next.data.recipe.read", "next.data.recipe.choose-the-first-fastq-or-a"],
    "reads/realign": ["next.data.recipe.read", "next.data.field.extracted-read-1-help"],
  },
  output_r2: {
    "reads/restore": ["next.data.field.output-r2", "next.data.field.output-r2-help"],
    "reads/bin-quality": ["next.data.field.output-r2", "next.data.field.output-r2-quality-help"],
  },
  r2: {
    "library/set": read2,
    ...forOps(["reads/convert", "qc/fastp", "qc/fastqc", "reads/align", "reads/archive", "reads/realign"], read2),
  },
  sample: {
    ...forOps(
      [
        "workflow/run",
        "ancestry/admixture",
        "ancestry/roh",
        "report/hirisplex-s",
        "health/callability",
        "health/panel/audit",
        "health/pgs",
        "health/pgx",
        "lookup/gene",
        "lineage/mt",
        "lineage/y",
        "lineage/y-private",
        "lookup/variant",
        "microarray/make",
        "consensus/cfasta",
        "consensus/hfasta",
        "report/make",
        "annotate/chain",
        "annotate/clinvar",
        "vcf/compare",
        "annotate/gnomad",
        "call/impute",
        "vcf/merge",
        "call/phase",
        "annotate/gnomad-sv",
        "vcf/export",
        "consensus/apply",
      ],
      vcfSample
    ),
    ...forOps(
      ["reads/align", "reads/realign"],
      ["next.data.recipe.sample-name", "next.data.recipe.written-to-the-read-group-of"]
    ),
    "reads/convert": readGroupSample,
    "vcf/site-evidence": ["next.data.field.evidence-sample", "next.data.field.evidence-sample-help"],
    "consensus/to-gvcf": [
      "next.data.recipe.output-vcf-sample-name",
      "next.data.recipe.name-the-genotype-column-written-to",
    ],
    "reads/merge": ["next.data.recipe.output-read-group-sample-sm", "next.data.recipe.use-this-sample-name-for-every"],
  },
  sex: {
    "health/panel/audit": ["next.data.field.calibration-sex", "next.data.field.calibration-sex-help"],
    "health/repeats": ["next.data.recipe.sex-for-ploidy", "next.data.field.repeat-sex-help"],
    "library/set": ["next.data.field.tester-sex"],
    "library/facts/set": ["next.data.recipe.sample-sex", "next.data.recipe.set-this-fact-for-the-sample"],
    "library/facts/unset": [
      "next.data.recipe.clear-the-saved-sex-override",
      "next.data.recipe.remove-the-saved-sex-without-changing",
    ],
  },
  sites: {
    "ancestry/relate": ["next.data.recipe.marker-panel", "next.data.recipe.choose-a-marker-vcf-for-this"],
    "qc/contamination": ["next.data.field.contamination-sites", "next.data.field.contamination-sites-help"],
    "qc/segments": ["next.data.recipe.marker-panel"],
    "vcf/site-evidence": ["next.data.field.evidence-sites", "next.data.field.evidence-sites-help"],
  },
  species: {
    ...forOps(["data/get", "data/check", "data/remove"], ["next.data.recipe.species"]),
    "reads/align": ["next.data.recipe.species", "next.data.recipe.choose-the-species-whose-reference-should"],
  },
  target: {
    "consensus/hfasta": ["next.data.field.haploid-target", "next.data.field.haploid-target-help"],
    "reads/region": ["next.data.recipe.chromosomes", "next.data.recipe.choose-the-chromosome-set-to-extract"],
    "microarray/liftover": ["next.data.recipe.target-build", "next.data.recipe.choose-the-build-to-write-the"],
    "microarray/to-vcf": ["next.data.recipe.target-build", "next.data.field.microarray-vcf-target-help"],
  },
  types: {
    "dev/fake-data": ["next.data.field.fake-data-types"],
    "call/all": ["next.data.recipe.what-to-call"],
  },
  vcf_input: {
    "call/cnv": ["next.data.recipe.variant-file", "next.data.field.cnv-vcf-help"],
    ...forOps(
      [
        "health/acmg",
        "health/callability",
        "health/pgx",
        "qc/vcf",
        "annotate/alphamissense",
        "annotate/custom",
        "vcf/compress",
        "annotate/cadd",
        "annotate/chain",
        "annotate/clinvar",
        "vcf/filter",
        "annotate/gerp",
        "annotate/gnomad",
        "annotate/gtex",
        "vcf/convert",
        "vcf/index",
        "vcf/merge",
        "annotate/pharmgkb",
        "annotate/phylop",
        "vcf/repair",
        "annotate/regulatory",
        "annotate/revel",
        "vcf/sort",
        "annotate/spliceai",
        "annotate/gnomad-sv",
        "vcf/export",
        "consensus/apply",
        "vcf/trio",
        "vcf/unindex",
      ],
      variantFileOverride
    ),
    "health/panel/audit": ["next.data.recipe.variant-file", "next.data.field.panel-audit-vcf-help"],
    "lookup/gene": ["next.data.recipe.variant-file", "next.data.field.gene-vcf-help"],
    "call/impute": ["next.data.recipe.genotype-vcf", "next.data.recipe.use-a-genotype-only-vcf-such"],
    "call/phase": ["next.data.recipe.variant-file", "next.data.recipe.choose-calls-to-phase-together-with"],
  },
  wes: {
    "qc/coverage": ["next.data.field.wes", "next.data.field.coverage-wes-help"],
    "reads/subset": ["next.data.field.wes", "next.data.field.subset-wes-help"],
    "call/small": ["next.data.field.wes-model", "next.data.field.wes-model-help"],
  },
};

// Operation-specific detail for field names that mean the same in every operation.
export const operationRefinements: Readonly<Record<string, Readonly<Record<string, FieldCopy>>>> = {
  "call/cnv": {
    bin_size: ["next.data.field.bin-size", "next.data.field.cnv-bin-size-help"],
  },
  "qc/segments": {
    input2: ["next.data.recipe.second-vcf-or-microarray-file", "next.data.field.segments-input2-help"],
    min_cm: ["next.data.field.min-cm", "next.data.field.segments-min-cm-help"],
  },
  ...Object.fromEntries(
    ["health/panel/audit", "vcf/site-evidence"].map((op) => [
      op,
      { alignment_reference: ["next.data.field.alignment-reference", "next.data.field.evidence-reference-help"] },
    ])
  ),
  "reads/extract": {
    gene: geneMap,
    t2t: ["next.yfull.t2tLabel", "next.yfull.t2tHelp"],
    y_scope: ["next.data.recipe.y-chromosome-scope", "next.data.recipe.associated-contigs-depend-on-the-verified"],
  },
  ...Object.fromEntries(["reads/convert", "reads/sort", "reads/subset"].map((op) => [op, { gene: geneMap }])),
  ...Object.fromEntries(
    ["health/cyp2d6", "health/hla", "health/repeats", "health/smn", "qc/contamination"].map((op) => [
      op,
      { input: grch37Or38Alignment },
    ])
  ),
  "ancestry/roh": {
    input: ["next.data.recipe.input-file", "next.data.field.roh-input-help"],
    min_gq: ["next.data.recipe.minimum-genotype-quality", "next.data.field.roh-min-gq-help"],
  },
  "report/hirisplex-s": {
    input: ["next.data.recipe.input-file", "next.guided.hirisplex.sourceHint"],
  },
  "health/callability": {
    ref: ["next.data.field.reference-library"],
  },
  "health/paralogs": {
    input: ["next.data.recipe.input-file", "next.data.field.paralogs-input-help"],
  },
  "health/pgs": {
    input: ["next.data.recipe.input-file", "next.data.recipe.choose-a-vcf-or-gvcf-if"],
  },
  "health/target-cnv": {
    input: ["next.data.recipe.input-file", "next.data.field.target-cnv-input-help"],
  },
  "microarray/identify": {
    detailed: [
      "next.data.recipe.include-detailed-file-facts",
      "next.data.recipe.summarize-calls-by-chromosome-and-save",
    ],
  },
  "qc/coverage": {
    status: ["next.data.field.status", "next.data.field.status-help"],
    table_format: ["next.data.recipe.table-format", "next.data.recipe.choose-the-format-of-the-depth"],
  },
  "lineage/mt": {
    tree: ["next.data.recipe.reference-tree", "next.data.field.mt-tree-help"],
  },
  "lineage/y": {
    cross_check: ["next.data.field.y-cross-check", "next.data.field.y-cross-check-help"],
    base_quality: ["next.data.field.base-quality", "next.data.field.y-base-quality-help"],
    min_reads: ["next.data.recipe.minimum-supporting-reads", "next.data.field.y-min-reads-help"],
    sample_age: ["next.data.field.y-sample-age", "next.data.field.y-sample-age-help"],
    tmrca_file: ["next.data.field.y-tmrca-file", "next.data.field.y-tmrca-file-help"],
  },
  "lineage/y-private": {
    input: ["next.data.recipe.input-file", "next.data.field.y-private-input-help"],
  },
  "lineage/y-str": {
    min_mapq: ["next.data.field.min-mapq", "next.data.field.ystr-min-mapq-help"],
  },
  "lookup/variant": {
    input: ["next.data.recipe.input-file", "next.data.field.lookup-input-help"],
  },
  "methylation/pileup": {
    input: ["next.data.recipe.input-file", "next.data.recipe.choose-a-coordinate-sorted-indexed-bam"],
    context: ["next.data.recipe.target-cytosines", "next.data.recipe.choose-cpg-sites-or-all-cytosines"],
    table_format: ["next.data.recipe.table-format", "next.data.recipe.parquet-also-saves-the-individual-sites"],
  },
  "methylation/regions": {
    input: ["next.data.recipe.input-file", "next.data.field.methylation-regions-input-help"],
    ref: ["next.data.recipe.reference", "next.data.field.methylation-regions-ref-help"],
  },
  "microarray/make": {
    min_gq: ["next.data.recipe.minimum-genotype-quality", "next.data.field.microarray-min-gq-help"],
    ploidy_file: ["next.data.field.ploidy-file", "next.data.field.microarray-ploidy-file-help"],
    table_format: ["next.data.recipe.table-format", "next.data.recipe.choose-a-format-to-also-save-2"],
  },
  "qc/multiqc": {
    input: ["next.data.recipe.report-manifest-or-folder", "next.data.recipe.choose-a-report-or-result-manifest"],
  },
  "consensus/compare": {
    input: ["next.data.recipe.raw-compare-input", "next.data.recipe.raw-compare-input-help"],
    input2: ["next.data.recipe.raw-compare-input2", "next.data.recipe.raw-compare-input2-help"],
  },
  inspect: {
    verify_md5: ["next.data.recipe.raw-info-verify-md5", "next.data.recipe.raw-info-verify-md5-help"],
  },
  "consensus/phase": {
    input: ["next.data.recipe.child", "next.data.recipe.raw-phase-child-help"],
    mother: ["next.data.recipe.mother", "next.data.recipe.raw-phase-mother-help"],
    father: ["next.data.recipe.father", "next.data.recipe.raw-phase-father-help"],
  },
  "reads/align": {
    input: ["next.data.field.reference-alignment", "next.data.field.reference-alignment-help"],
  },
  "reads/archive": {
    output: ["next.data.field.archive-output", "next.data.field.archive-output-help"],
  },
  "reads/basecall": {
    input: ["next.data.recipe.input-file", "next.data.recipe.choose-a-pod5-file-or-a"],
  },
  "reads/convert": {
    input: ["next.data.recipe.input-file", "next.data.field.reads-convert-input-help"],
  },
  "reads/merge": {
    inputs: ["next.data.recipe.input-files", "next.data.recipe.choose-two-or-more-coordinate-sorted"],
  },
  "reads/restore": {
    input: ["next.data.recipe.input-file", "next.data.field.restore-input-help"],
    output: ["next.data.field.restored-read-1", "next.data.field.restored-read-1-help"],
  },
  "ref/index": { ref: ["next.data.recipe.reference-fasta", "next.data.recipe.choose-the-fasta-file-to-index"] },
  "ref/list": { ref: ["next.data.recipe.reference-fasta", "next.data.field.dense-sa-ref-help"] },
  "ref/remove": { ref: ["next.data.recipe.reference-fasta", "next.data.field.dense-sa-ref-help"] },
  "report/make": { input: ["next.data.recipe.input-file", "next.data.field.report-input-help"] },
  "annotate/chain": {
    table_format: ["next.data.recipe.table-format", "next.data.recipe.choose-the-format-used-when-you"],
  },
  "call/small": {
    ont: ["next.data.field.ont", "next.data.field.deepvariant-ont-help"],
    model_type: ["next.data.recipe.model", "next.data.recipe.detects-ont-reads-and-ultima-flow"],
    reference_evidence: ["next.data.recipe.matching-sites-too", "next.data.recipe.also-write-a-gvcf-with-reference"],
  },
  "call/impute": { input: ["next.data.recipe.input-file", "next.data.field.impute-input-help"] },
  "call/sv": {
    caller: ["next.data.recipe.caller", "next.data.field.sv-caller-help"],
  },
  "vcf/compare": {
    ref: ["next.data.recipe.reference", "next.data.field.compare-ref-help"],
    reference_evidence: ["next.data.field.reference-evidence", "next.data.field.compare-reference-evidence-help"],
  },
  "vcf/trio": {
    proband: ["next.data.recipe.child", "next.data.recipe.choose-the-child-s-vcf-or"],
    mother: ["next.data.recipe.mother", "next.data.recipe.choose-the-mother-s-file-use"],
    father: ["next.data.recipe.father", "next.data.recipe.choose-the-father-s-file-use"],
  },
  "annotate/vep": {
    input: ["next.data.recipe.input-file", "next.data.recipe.choose-variants-aligned-reads-or-a"],
    ploidy_file: ["next.data.field.ploidy-file", "next.data.field.vep-ploidy-file-help"],
  },
};
