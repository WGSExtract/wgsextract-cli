import { chips, destinations } from "../guided/dna-test.ts";
import type { MockupOperation } from "./catalog.ts";
import { message } from "../locale.ts";
import { pgsRecipe } from "./pgs-recipe.ts";
import { yHaplogroupRecipe } from "./lineage-recipes.ts";

import { choice, field, segments, toggle, type Recipe } from "./recipe-types.ts";

import {
  evidence,
  alignmentFormat,
  tableFormat,
  region,
  panelRegion,
  ref,
  targetReference,
  aligner,
  faster,
  yScope,
  chainSteps,
  gtexExport,
  scoreCaveat,
  chainOptions,
  recipe,
} from "./recipe-shared.ts";

// Layout and explanation only. The live operation remains the authority for accepted values and defaults.
export const recipes: Readonly<Record<MockupOperation, Recipe>> = {
  realign: {
    action: "next.data.recipe.start-realign",
    output: "next.data.recipe.realigned-bam-or-cram",
    topic: "reference",
    more: "next.data.recipe.aligner-and-resources",
    dryRun: true,
    summary: "next.data.recipe.map-an-aligned-genome-to-a",
    lesson: "next.data.recipe.realigning-once-to-the-build-your",
    rows: [targetReference, alignmentFormat, aligner, faster],
  },
  align: {
    action: "next.data.recipe.start-aligning",
    output: "next.data.recipe.aligned-bam-or-cram",
    topic: "sequencing",
    more: "next.data.recipe.aligner-and-resources",
    summary: "next.data.recipe.map-raw-reads-to-a-reference",
    lesson: "next.data.recipe.use-read-for-paired-end-data",
    rows: [
      targetReference,
      alignmentFormat,
      aligner,
      faster,
      field("sample", "next.data.recipe.sample-name", "next.data.recipe.written-to-the-read-group-of"),
    ],
  },
  "vcf/call": {
    action: "next.data.recipe.call-variants",
    output: "next.data.recipe.variant-calls-vcf",
    topic: "variants",
    more: "next.data.recipe.resources",
    summary: "next.data.recipe.find-differences-from-the-reference-in",
    lesson: "next.data.recipe.choose-which-changes-to-call-if",
    rows: [
      {
        name: "types",
        label: "next.data.recipe.what-to-call",
        control: "checklist",
        help: "next.data.recipe.choose-one-or-more-types-of",
        choices: [
          choice("snp", "next.data.recipe.snps", "next.data.recipe.single-letter-changes"),
          choice("indel", "next.data.recipe.indels", "next.data.recipe.small-insertions-and-deletions"),
          choice("sv", "next.data.recipe.structural-variants", "next.data.recipe.larger-changes-such-as-deletions-or"),
          choice(
            "cnv",
            "next.data.recipe.copy-number-changes",
            "next.data.recipe.gains-and-losses-inferred-from-sequencing"
          ),
        ],
      },
      region,
      segments(
        "reference_evidence",
        "next.data.recipe.small-variant-output",
        [choice("none", "next.data.recipe.variant-vcfs"), choice("gvcf", "next.data.recipe.gvcf-for-snps-and-indels")],
        "next.data.recipe.a-gvcf-adds-reference-evidence-and"
      ),
      toggle("merge", "next.data.recipe.one-merged-vcf", "next.data.recipe.combine-selected-variant-types-in-one"),
    ],
  },
  "vcf/deepvariant": {
    action: "next.data.recipe.start-deepvariant",
    output: "next.data.recipe.small-variant-calls-vcf",
    topic: "variants",
    dryRun: true,
    summary: "next.data.recipe.call-snps-and-small-insertions-and",
    lesson: "next.data.recipe.deepvariant-classifies-evidence-from-aligned-reads",
    rows: [
      toggle("gpu", "next.data.recipe.use-the-gpu", "next.data.recipe.check-inputs-to-validate-accelerator-and"),
      {
        name: "model_type",
        label: "next.data.recipe.model",
        control: "select",
        unset: "next.data.recipe.automatic",
        help: "next.data.recipe.detects-ont-reads-and-ultima-flow",
        choices: [
          choice("WGS", "next.data.recipe.whole-genome-wgs"),
          choice("WES", "next.data.recipe.exome-wes"),
          choice("PACBIO", "next.data.recipe.pacbio-hifi"),
          choice("HYBRID_PACBIO_ILLUMINA", "next.data.recipe.pacbio-illumina"),
          choice("ULTIMA", "next.data.recipe.ultima"),
          choice("ONT_R104", "next.data.recipe.nanopore-r10"),
        ],
      },
      region,
      evidence,
    ],
  },
  "vep/run": {
    action: "next.data.recipe.annotate-with-vep",
    output: "next.data.recipe.annotated-variants",
    topic: "health",
    summary: "next.data.recipe.label-variants-with-genes-transcripts-and",
    lesson: "next.data.recipe.consequences-describe-changes-to-the-sequence",
    rows: [
      segments(
        "engine",
        "next.data.recipe.engine",
        [choice("ensembl", "next.data.recipe.ensembl-vep"), choice("vep-rs", "next.data.recipe.vep-rs")],
        "next.data.recipe.use-the-engine-that-matches-your"
      ),
      segments(
        "preset",
        "next.data.recipe.what-to-add",
        [choice("everything", "next.data.recipe.everything"), choice("fast", "next.data.recipe.fast")],
        "next.data.recipe.fast-omits-some-annotations-including-population"
      ),
      segments(
        "format",
        "next.data.recipe.output",
        [
          choice("vcf", "next.data.recipe.vcf"),
          choice("tab", "next.data.recipe.table"),
          choice("json", "next.data.recipe.json"),
        ],
        "next.data.recipe.choose-vcf-for-downstream-variant-tools"
      ),
      {
        name: "vep_assembly",
        control: "segments",
        get label() {
          return message("next.recipe.fact.reference_build");
        },
        get help() {
          return message("next.recipe.vepAssembly");
        },
      },
      field(
        "vep_cache",
        "Local annotation cache",
        "Check inputs to resolve and validate the cache for the selected engine and assembly."
      ),
    ],
  },
  "vcf/table": {
    action: "next.data.recipe.make-the-table",
    output: "next.data.recipe.variant-table-and-optional-sqlite-index",
    topic: "variants",
    summary: "next.data.recipe.turn-variant-calls-and-annotations-into",
    lesson: "next.data.recipe.the-table-has-one-row-per",
    rows: [
      { ...tableFormat, label: "next.data.recipe.format" },
      toggle("no_sqlite", "next.data.recipe.only-the-table", "next.data.recipe.skip-building-the-sqlite-index-used"),
      field("sample", "next.data.recipe.vcf-sample", "next.data.recipe.choose-the-exact-column-name-when"),
      panelRegion,
      field("gene", "next.data.recipe.gene"),
    ],
  },
  report: {
    action: "next.data.recipe.make-the-report",
    output: "next.data.recipe.personal-report-and-evidence-tables",
    topic: "health",
    summary: "next.data.recipe.collect-results-already-saved-for-a",
    lesson: "next.data.recipe.choose-a-named-vcf-or-a",
    get caveat() {
      return message("next.recipe.reportScope");
    },
    rows: [
      "workspace",
      {
        name: "gene_list",
        label: "next.data.recipe.health-genes",
        control: "suggest",
        choices: [
          choice("acmg-sf-3.3", "next.data.recipe.acmg-sf-v3"),
          choice("acmg-sf-3.2", "next.data.recipe.acmg-sf-v3-2"),
        ],
        help: "next.data.recipe.choose-an-installed-list-or-enter",
      },
      { ...tableFormat, label: "next.data.recipe.findings-table" },
    ],
  },
  "vcf/trio": {
    action: "next.data.recipe.analyse-the-trio",
    output: "next.data.recipe.candidate-inheritance-findings",
    topic: "variants",
    summary: "next.data.recipe.compare-a-child-s-variants-with",
    lesson: "next.data.recipe.the-files-need-a-shared-build",
    sourceRoles: {
      proband: "next.data.recipe.child",
      mother: "next.data.recipe.mother",
      father: "next.data.recipe.father",
    },
    rows: [
      segments("mode", "next.data.recipe.inheritance-pattern", [
        choice("denovo", "next.data.recipe.new-in-the-child"),
        choice("recessive", "next.data.recipe.recessive"),
        choice("comphet", "next.data.recipe.compound-het"),
        choice("all", "next.data.recipe.all"),
      ]),
      region,
      "min_depth",
      "proband_sex",
    ],
  },
  "vcf/chain-annotate": {
    action: "next.data.recipe.run-chain",
    output: "next.data.recipe.one-annotated-vcf",
    topic: "health",
    title: "next.data.recipe.annotation-recipe",
    dryRun: true,
    bedScope: true,
    summary: "next.data.recipe.run-annotations-in-order-on-one",
    lesson: "next.data.recipe.check-that-the-data-for-each",
    rows: [
      {
        name: "annotations",
        label: "next.data.recipe.steps-in-order",
        control: "ordered",
        choices: chainSteps,
        finalExport: gtexExport,
      },
      field("region", "next.data.recipe.region", "next.data.recipe.annotate-the-whole-input-enter-genomic"),
      ...chainOptions.slice(1),
    ],
  },
  "health/acmg": {
    action: "next.data.recipe.classify-for-research",
    output: "next.data.recipe.research-classifications",
    topic: "health",
    summary: "next.data.recipe.explore-fastvep-s-automated-acmg-amp",
    lesson: "next.data.recipe.requires-a-grch38-vcf-annotated-with",
    caveat: "next.data.recipe.requires-a-vep-rs-annotated-vcf",
    rows: [
      toggle("research_acmg", "next.data.recipe.i-understand-this-is-for-research"),
      segments(
        "site_data",
        "next.data.recipe.gnomad-and-spliceai-evidence",
        [
          choice("auto", "next.data.recipe.automatic-offline"),
          choice("library", "next.data.recipe.installed-library"),
          { value: "per-run", label: "next.data.recipe.per-run-remote-lookups", disabled: true },
        ],
        "next.data.recipe.per-run-lookups-are-unavailable-in"
      ),
    ],
  },

  "ancestry/admixture": recipe(
    "next.data.run.qc-ancestry.action",
    "next.data.run.qc-ancestry.output",
    "next.data.run.qc-ancestry.lesson",
    "build",
    "sample",
    "bootstrap"
  ),
  "vcf/annotate": recipe(
    "next.data.run.vcf-annotate.action",
    "next.data.run.vcf-annotate.output",
    "next.data.run.vcf-annotate.lesson",
    field("ann_vcf", "next.data.recipe.annotation-source"),
    field("cols", "next.data.recipe.columns-to-copy")
  ),
  basecall: recipe(
    "next.data.run.basecall.action",
    "next.data.run.basecall.output",
    "next.data.run.basecall.lesson",
    "input",
    field("model", "next.data.recipe.basecalling-model"),
    "modified_bases",
    "device"
  ),
  "analyze/batch-gen": recipe(
    "next.data.run.analyze-batch-gen.action",
    "next.data.run.analyze-batch-gen.output",
    "next.data.run.analyze-batch-gen.lesson",
    "directory",
    "output"
  ),
  "health/callability": recipe(
    "next.data.run.vcf-callability.action",
    "next.data.run.vcf-callability.output",
    "next.data.run.vcf-callability.lesson",
    "gene_list",
    "panel",
    "exons",
    "sample"
  ),
  "info/chip": recipe(
    "next.data.run.info-chip.action",
    "next.data.run.info-chip.output",
    "next.data.run.info-chip.lesson",
    "detailed",
    "list_revisions"
  ),
  "extract/region": recipe(
    "next.data.run.extract-region.action",
    "next.data.run.extract-region.output",
    "next.data.run.extract-region.lesson",
    segments("target", "next.data.recipe.chromosomes", [
      choice("mt", "next.data.recipe.mitochondrial"),
      choice("y", "next.data.recipe.y"),
      choice("ymt", "next.data.recipe.y-mitochondrial"),
      choice("autox", "next.data.recipe.x"),
    ]),
    {
      name: "formats",
      label: "next.data.recipe.output-formats",
      control: "checklist",
      choices: [
        choice("bam", "next.data.recipe.bam", "next.data.recipe.aligned-reads"),
        choice("vcf", "next.data.recipe.vcf", "next.data.recipe.called-variants"),
        choice("fasta", "next.data.recipe.fasta", "next.data.recipe.consensus-sequence"),
      ],
    },
    yScope
  ),
  "extract/y-mt-extract": recipe(
    "next.data.run.extract-y-mt-extract.action",
    "next.data.run.extract-y-mt-extract.output",
    "next.data.run.extract-y-mt-extract.lesson",
    yScope
  ),
  "vcf/clair3": recipe(
    "next.data.run.vcf-clair3.action",
    "next.data.run.vcf-clair3.output",
    "next.data.run.vcf-clair3.lesson",
    "model",
    region,
    evidence,
    "gpu"
  ),
  "vcf/clinvar": {
    ...recipe(
      "next.data.run.vcf-clinvar.action",
      "next.data.run.vcf-clinvar.output",
      "next.data.run.vcf-clinvar.lesson",
      field("clinvar_file", "next.data.recipe.local-clinvar-data"),
      "sample",
      "annotation_only"
    ),
    summary: "next.data.recipe.add-reported-clinvar-classifications-and-supporting",
    topic: "health",
    caveat: "next.data.recipe.not-a-diagnosis-clinvar-entries-can",
  },
  "vcf/cnv": recipe(
    "next.data.run.vcf-cnv.action",
    "next.data.run.vcf-cnv.output",
    "next.data.run.vcf-cnv.lesson",
    region,
    field("ploidy", "next.data.recipe.baseline-copies")
  ),
  "analyze/comprehensive": {
    ...recipe(
      "next.data.run.analyze-comprehensive.action",
      "next.data.run.analyze-comprehensive.output",
      "next.data.run.analyze-comprehensive.lesson",
      "vcf_inputs",
      "sample",
      "skip_calling"
    ),
    title: "next.data.recipe.sample-analysis-recipe",
    dryRun: true,
  },
  "vcf/to-fasta": recipe(
    "next.data.run.vcf-to-fasta.action",
    "next.data.run.vcf-to-fasta.output",
    "next.data.run.vcf-to-fasta.lesson",
    region,
    "sample",
    segments("haplotype", "next.data.recipe.apply-alleles", [
      choice("iupac", "next.data.recipe.iupac"),
      choice("alt", "next.data.recipe.all-alternate-alleles"),
      choice("1", "next.data.recipe.haplotype"),
      choice("2", "next.data.recipe.haplotype-2"),
    ]),
    segments("uncalled", "next.data.recipe.uncalled-positions", [
      choice("auto", "next.data.recipe.automatic"),
      choice("n", "next.data.recipe.write-n"),
      choice("ref", "next.data.recipe.reference-base"),
    ]),
    "mask"
  ),
  "qc/contamination": recipe(
    "next.data.run.qc-contamination.action",
    "next.data.run.qc-contamination.output",
    "next.data.run.qc-contamination.lesson",
    segments(
      "sites",
      "next.data.recipe.marker-panel",
      [choice("100k", "next.data.recipe.k"), choice("10k", "next.data.recipe.k-2")],
      "next.data.recipe.the-smaller-panel-is-faster-but"
    )
  ),
  "bam/to-cram": recipe(
    "next.data.run.bam-to-cram.action",
    "next.data.run.bam-to-cram.output",
    "next.data.run.bam-to-cram.lesson",
    segments(
      "cram_version",
      "next.data.recipe.cram-version",
      undefined,
      "next.data.recipe.version-is-the-compatibility-default"
    ),
    ref,
    region,
    "gene"
  ),
  "bam/to-bam": recipe(
    "next.data.run.bam-to-bam.action",
    "next.data.run.bam-to-bam.output",
    "next.data.run.bam-to-bam.lesson",
    ref,
    region,
    "gene"
  ),
  "bam/to-ubam": recipe(
    "next.data.run.bam-to-ubam.action",
    "next.data.run.bam-to-ubam.output",
    "next.data.run.bam-to-ubam.lesson",
    "r1",
    "r2",
    "sample",
    "library",
    "platform"
  ),
  "bam/unalign": recipe(
    "next.data.run.bam-unalign.action",
    "next.data.run.bam-unalign.output",
    "next.data.run.bam-unalign.lesson",
    "se",
    region,
    "gene"
  ),
  "info/coverage-sample": recipe(
    "next.data.run.info-coverage-sample.action",
    "next.data.run.info-coverage-sample.output",
    "next.data.run.info-coverage-sample.lesson",
    region,
    tableFormat
  ),
  "info/calculate-coverage": {
    ...recipe(
      "next.data.run.info-calculate-coverage.action",
      "next.data.run.info-calculate-coverage.output",
      "next.data.run.info-calculate-coverage.lesson",
      "with_bins",
      field("region", "next.data.recipe.region", "next.data.recipe.use-the-whole-alignment-or-enter"),
      "by",
      field(
        "min_depth",
        "next.data.recipe.depth-threshold-for-targets",
        "next.data.recipe.flag-targets-whose-average-coverage-is"
      ),
      tableFormat
    ),
    summary: "next.data.recipe.measure-how-deeply-and-how-evenly",
  },
  "raw/to-fasta": recipe(
    "next.data.run.raw-to-fasta.action",
    "next.data.run.raw-to-fasta.output",
    "next.data.run.raw-to-fasta.lesson",
    "output",
    region,
    "sample",
    "uncalled",
    "compress"
  ),
  "raw/from-fasta": recipe(
    "next.data.run.raw-from-fasta.action",
    "next.data.run.raw-from-fasta.output",
    "next.data.run.raw-from-fasta.lesson",
    "input",
    "output",
    "sample",
    "emit_nocall_blocks"
  ),
  info: recipe(
    "next.data.run.info.action",
    "next.data.run.info.output",
    "next.data.run.info.lesson",
    "detailed",
    "cache"
  ),
  "bam/identify": recipe(
    "next.data.run.bam-identify.action",
    "next.data.run.bam-identify.output",
    "next.data.run.bam-identify.lesson"
  ),
  "fastq/info": recipe(
    "next.data.run.fastq-info.action",
    "next.data.run.fastq-info.output",
    "next.data.run.fastq-info.lesson"
  ),
  "vcf/info": recipe("next.data.run.vcf-info.action", "next.data.run.vcf-info.output", "next.data.run.vcf-info.lesson"),
  "vcf/filter": recipe(
    "next.data.run.vcf-filter.action",
    "next.data.run.vcf-filter.output",
    "next.data.run.vcf-filter.lesson",
    panelRegion,
    "gene",
    field("expr", "next.data.recipe.include-expression"),
    "exclude_near_gaps"
  ),
  "vcf/freebayes": recipe(
    "next.data.run.vcf-freebayes.action",
    "next.data.run.vcf-freebayes.output",
    "next.data.run.vcf-freebayes.lesson",
    region,
    "qc_min_depth"
  ),
  "vcf/gatk": recipe(
    "next.data.run.vcf-gatk.action",
    "next.data.run.vcf-gatk.output",
    "next.data.run.vcf-gatk.lesson",
    region,
    evidence,
    "scatter",
    "gpu"
  ),
  "info/gene": recipe(
    "next.data.run.info-gene.action",
    "next.data.run.info-gene.output",
    "next.data.run.info-gene.lesson",
    "gene",
    "build",
    "sample",
    "export"
  ),
  "vcf/impute": recipe(
    "next.data.run.vcf-impute.action",
    "next.data.run.vcf-impute.output",
    "next.data.run.vcf-impute.lesson",
    field("input", "next.data.recipe.aligned-reads-2"),
    field("vcf_input", "next.data.recipe.genotype-vcf"),
    "chromosomes",
    "sample",
    "min_gp",
    "min_info"
  ),
  "bam/merge": recipe(
    "next.data.run.bam-merge.action",
    "next.data.run.bam-merge.output",
    "next.data.run.bam-merge.lesson",
    "output",
    toggle("cram", "next.data.recipe.write-cram"),
    "attach_rg",
    "sample"
  ),
  "vcf/merge": recipe(
    "next.data.run.vcf-merge.action",
    "next.data.run.vcf-merge.output",
    "next.data.run.vcf-merge.lesson",
    field("extra_vcf", "next.data.recipe.other-variant-files"),
    "sample",
    "output"
  ),
  "methylation/pileup": recipe(
    "next.data.run.methylation-pileup.action",
    "next.data.run.methylation-pileup.output",
    "next.data.run.methylation-pileup.lesson",
    region,
    segments("context", "next.data.recipe.target-cytosines", [
      choice("cpg", "next.data.recipe.cpg-sites"),
      choice("all", "next.data.recipe.all-cytosines"),
    ]),
    "hydroxymethyl",
    "combine_strands",
    tableFormat
  ),
  microarray: {
    ...recipe(
      "next.data.run.microarray.action",
      "next.data.run.microarray.output",
      "next.data.run.microarray.lesson",
      {
        name: "formats",
        label: "next.data.recipe.which-files",
        control: "checklist",
        editList: "next.data.recipe.other-format-ids",
        help: "next.data.recipe.these-files-are-written-locally-wgs",
        choices: [
          ...destinations
            .filter(({ key }) => key !== "myheritage")
            .map(({ key, name, description }) => choice(key, name, description)),
          ...chips.map(({ value, name }) => choice(value, name)),
          choice(
            "aadr_1240k",
            "next.data.recipe.aadr-k-research",
            "next.data.recipe.research-panel-in-plink-and-eigenstrat"
          ),
        ],
      },
      "strand_ambiguous",
      {
        name: "assume_hom_ref",
        control: "switch",
        get label() {
          return message("next.recipe.assumeHomRef");
        },
        get help() {
          return message("next.recipe.assumeHomRefHelp");
        },
      },
      "min_gq",
      "min_dp",
      "call_reasons",
      tableFormat
    ),
    summary: "next.data.recipe.export-selected-markers-in-formats-used",
  },
  "lineage/mt": recipe(
    "next.data.run.lineage-mt-haplogroup.action",
    "next.data.run.lineage-mt-haplogroup.output",
    "next.data.run.lineage-mt-haplogroup.lesson",
    "tree",
    "sample",
    "contamination"
  ),
  "extract/mito-fasta": recipe(
    "next.data.run.extract-mito-fasta.action",
    "next.data.run.extract-mito-fasta.output",
    "next.data.run.extract-mito-fasta.lesson"
  ),
  "extract/mito-vcf": recipe(
    "next.data.run.extract-mito-vcf.action",
    "next.data.run.extract-mito-vcf.output",
    "next.data.run.extract-mito-vcf.lesson"
  ),
  "extract/mt-bam": recipe(
    "next.data.run.extract-mt-bam.action",
    "next.data.run.extract-mt-bam.output",
    "next.data.run.extract-mt-bam.lesson"
  ),
  "qc/multiqc": recipe(
    "next.data.run.qc-multiqc.action",
    "next.data.run.qc-multiqc.output",
    "next.data.run.qc-multiqc.lesson",
    field("input", "next.data.recipe.report-manifest-or-folder"),
    "force"
  ),
  "qc/multiqc-metrics": recipe(
    "next.data.run.qc-multiqc-metrics.action",
    "next.data.run.qc-multiqc-metrics.output",
    "next.data.run.qc-multiqc-metrics.lesson",
    field("input", "next.data.recipe.result-manifest-or-folder")
  ),
  "health/panel/audit": recipe(
    "next.data.run.panel-audit.action",
    "next.data.run.panel-audit.output",
    "next.data.run.panel-audit.lesson",
    "panel",
    "gvcf",
    "build",
    "sample",
    "research_panel",
    tableFormat
  ),
  "health/panel/bed": recipe(
    "next.data.run.panel-bed.action",
    "next.data.run.panel-bed.output",
    "next.data.run.panel-bed.lesson",
    "genes",
    "gene_file",
    "panel",
    "presets",
    "build",
    "pad_kb"
  ),
  "pet-align": recipe(
    "next.data.run.pet-align.action",
    "next.data.run.pet-align.output",
    "next.data.run.pet-align.lesson",
    "species",
    "r1",
    "r2",
    alignmentFormat
  ),
  "health/pgs": pgsRecipe,
  "health/pgx": recipe(
    "next.data.run.vcf-pharmcat.action",
    "next.data.run.vcf-pharmcat.output",
    "next.data.run.vcf-pharmcat.lesson",
    "sample",
    "alignment",
    "outside_call"
  ),
  "vcf/pharmgkb": recipe(
    "next.data.run.vcf-pharmgkb.action",
    "next.data.run.vcf-pharmgkb.output",
    "next.data.run.vcf-pharmgkb.lesson",
    field("pharmgkb_file", "next.data.recipe.local-pharmgkb-data")
  ),
  "vcf/phase": recipe(
    "next.data.run.vcf-phase.action",
    "next.data.run.vcf-phase.output",
    "next.data.run.vcf-phase.lesson",
    "vcf_input",
    "sample",
    "phaser",
    region,
    "haplotag"
  ),
  "qc/fastqc": recipe(
    "next.data.run.qc-fastqc.action",
    "next.data.run.qc-fastqc.output",
    "next.data.run.qc-fastqc.lesson",
    "r2",
    "multiqc"
  ),
  "qc/fastp": recipe(
    "next.data.run.qc-fastp.action",
    "next.data.run.qc-fastp.output",
    "next.data.run.qc-fastp.lesson",
    "r1",
    "r2"
  ),
  "extract/bam-subset": recipe(
    "next.data.run.extract-bam-subset.action",
    "next.data.run.extract-bam-subset.output",
    "next.data.run.extract-bam-subset.lesson",
    field("fraction", "next.data.recipe.fraction-to-keep"),
    region,
    "gene"
  ),
  "extract/custom": {
    ...recipe(
      "next.data.run.extract-custom.action",
      "next.data.run.extract-custom.output",
      "next.data.run.extract-custom.lesson",
      field("region", "next.data.recipe.region", "next.data.recipe.choose-chromosomes-a-gene-or-coordinates"),
      "gene"
    ),
    wholeRegion: false,
  },
  "ancestry/relate": {
    ...recipe(
      "next.data.run.qc-relate.action",
      "next.data.run.qc-relate.output",
      "next.data.run.qc-relate.lesson",
      "sites",
      "ped",
      "ancestry",
      tableFormat
    ),
    summary: "next.data.recipe.compare-local-dna-files-to-estimate",
  },
  "repair/ftdna-bam": recipe(
    "next.data.run.repair-ftdna-bam.action",
    "next.data.run.repair-ftdna-bam.output",
    "next.data.run.repair-ftdna-bam.lesson",
    "output"
  ),
  "repair/ftdna-vcf": recipe(
    "next.data.run.repair-ftdna-vcf.action",
    "next.data.run.repair-ftdna-vcf.output",
    "next.data.run.repair-ftdna-vcf.lesson",
    "output"
  ),
  "sample/show": recipe(
    "next.data.run.sample-show.action",
    "next.data.run.sample-show.output",
    "next.data.run.sample-show.lesson",
    "workspace"
  ),
  "sample/set": recipe(
    "next.data.run.sample-set.action",
    "next.data.run.sample-set.output",
    "next.data.run.sample-set.lesson",
    "workspace",
    "sex",
    "platform"
  ),
  "sample/unset": recipe(
    "next.data.run.sample-unset.action",
    "next.data.run.sample-unset.output",
    "next.data.run.sample-unset.lesson",
    "workspace",
    "sex",
    "platform"
  ),
  "sign/create": recipe(
    "next.data.run.sign-create.action",
    "next.data.run.sign-create.output",
    "next.data.run.sign-create.lesson",
    "output"
  ),
  "sign/verify": recipe(
    "next.data.run.sign-verify.action",
    "next.data.run.sign-verify.output",
    "next.data.run.sign-verify.lesson",
    "manifest",
    "signature",
    "public_key",
    "allowed_signers"
  ),
  "bam/sort": recipe(
    "next.data.run.bam-sort.action",
    "next.data.run.bam-sort.output",
    "next.data.run.bam-sort.lesson",
    region,
    "gene"
  ),
  "bam/index": recipe(
    "next.data.run.bam-index.action",
    "next.data.run.bam-index.output",
    "next.data.run.bam-index.lesson"
  ),
  "bam/unsort": recipe(
    "next.data.run.bam-unsort.action",
    "next.data.run.bam-unsort.output",
    "next.data.run.bam-unsort.lesson"
  ),
  "bam/unindex": recipe(
    "next.data.run.bam-unindex.action",
    "next.data.run.bam-unindex.output",
    "next.data.run.bam-unindex.lesson"
  ),
  "vcf/index": recipe(
    "next.data.run.vcf-index.action",
    "next.data.run.vcf-index.output",
    "next.data.run.vcf-index.lesson"
  ),
  "vcf/bgzf": recipe(
    "next.data.run.vcf-bgzf.action",
    "next.data.run.vcf-bgzf.output",
    "next.data.run.vcf-bgzf.lesson",
    "output"
  ),
  "ref/index": recipe(
    "next.data.run.ref-index.action",
    "next.data.run.ref-index.output",
    "next.data.run.ref-index.lesson",
    "ref"
  ),
  "vcf/sv": recipe(
    "next.data.run.vcf-sv.action",
    "next.data.run.vcf-sv.output",
    "next.data.run.vcf-sv.lesson",
    "caller",
    region,
    "tandem_repeats"
  ),
  "vcf/sv-freq": recipe(
    "next.data.run.vcf-sv-freq.action",
    "next.data.run.vcf-sv-freq.output",
    "next.data.run.vcf-sv-freq.lesson",
    "gnomad_sv_file",
    "gnomad_lr_file",
    "min_overlap",
    "max_distance",
    "min_size_similarity"
  ),
  "health/hla": recipe(
    "next.data.run.typing-hla.action",
    "next.data.run.typing-hla.output",
    "next.data.run.typing-hla.lesson",
    "hla_index"
  ),
  "health/cyp2d6": recipe(
    "next.data.run.typing-cyp2d6.action",
    "next.data.run.typing-cyp2d6.output",
    "next.data.run.typing-cyp2d6.lesson"
  ),
  "health/smn": recipe(
    "next.data.run.typing-smn.action",
    "next.data.run.typing-smn.output",
    "next.data.run.typing-smn.lesson"
  ),
  "health/repeats": recipe(
    "next.data.run.typing-str.action",
    "next.data.run.typing-str.output",
    "next.data.run.typing-str.lesson",
    "caller",
    "catalog",
    "catalog_format",
    "loci",
    tableFormat
  ),
  "extract/unmapped": recipe(
    "next.data.run.extract-unmapped.action",
    "next.data.run.extract-unmapped.output",
    "next.data.run.extract-unmapped.lesson",
    "fastq"
  ),
  "qc/vcf": recipe("next.data.run.qc-vcf.action", "next.data.run.qc-vcf.output", "next.data.run.qc-vcf.lesson"),
  "extract/ydna-bam": recipe(
    "next.data.run.extract-ydna-bam.action",
    "next.data.run.extract-ydna-bam.output",
    "next.data.run.extract-ydna-bam.lesson",
    yScope,
    "poz"
  ),
  "extract/ydna-vcf": recipe(
    "next.data.run.extract-ydna-vcf.action",
    "next.data.run.extract-ydna-vcf.output",
    "next.data.run.extract-ydna-vcf.lesson",
    yScope,
    "ybrowse"
  ),
  "lineage/y": yHaplogroupRecipe,
  "lineage/y-str": recipe(
    "next.data.run.lineage-y-str.action",
    "next.data.run.lineage-y-str.output",
    "next.data.run.lineage-y-str.lesson",
    field("input", "next.data.recipe.alignment", "next.data.recipe.choose-a-bam-or-cram-to"),
    "panel",
    "build",
    "min_reads",
    "min_fraction"
  ),
  "vcf/gnomad": recipe(
    "next.data.run.vcf-gnomad.action",
    "next.data.run.vcf-gnomad.output",
    scoreCaveat,
    "gnomad_file",
    "max_af",
    "sample"
  ),
  "vcf/revel": recipe(
    "next.data.run.vcf-revel.action",
    "next.data.run.vcf-revel.output",
    scoreCaveat,
    "revel_file",
    "min_score"
  ),
  "vcf/alphamissense": recipe(
    "next.data.run.vcf-alphamissense.action",
    "next.data.run.vcf-alphamissense.output",
    scoreCaveat,
    "am_file",
    "min_score"
  ),
  "vcf/cadd": recipe(
    "next.data.run.vcf-cadd.action",
    "next.data.run.vcf-cadd.output",
    scoreCaveat,
    "cadd_file",
    "cadd_indel_file",
    "min_score"
  ),
  "vcf/spliceai": recipe(
    "next.data.run.vcf-spliceai.action",
    "next.data.run.vcf-spliceai.output",
    scoreCaveat,
    "spliceai_file"
  ),
  "vcf/gerp": recipe(
    "next.data.run.vcf-gerp.action",
    "next.data.run.vcf-gerp.output",
    scoreCaveat,
    "gerp_file",
    "min_score"
  ),
  "vcf/phylop": recipe(
    "next.data.run.vcf-phylop.action",
    "next.data.run.vcf-phylop.output",
    scoreCaveat,
    "phylop_file",
    "min_score"
  ),
};
