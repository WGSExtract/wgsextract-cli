import { chips, destinations } from "../guided/dna-test.ts";
import type { CatalogOperation } from "./catalog.ts";

export interface RecipeChoice {
  value: string;
  label: string;
  help?: string;
  disabled?: boolean;
}

export interface RecipeField {
  name: string;
  label?: string;
  help?: string;
  control?: "segments" | "select" | "switch" | "checklist" | "ordered" | "suggest";
  choices?: readonly RecipeChoice[];
  finalExport?: RecipeChoice;
  unset?: string;
  editList?: string;
}

export interface Recipe {
  rows: readonly (string | RecipeField)[];
  title?: string;
  more?: string;
  dryRun?: boolean;
  sourceRoles?: Readonly<Record<string, string>>;
  wholeRegion?: boolean;
  bedScope?: boolean;
  action: string;
  output: string;
  lesson: string;
  topic?: "files" | "reference" | "variants" | "health" | "ancestry" | "sequencing" | "privacy";
  summary: string;
  caveat?: string;
}

const choice = (value: string, label: string, help?: string): RecipeChoice => ({ value, label, help });
const segments = (name: string, label: string, choices?: readonly RecipeChoice[], help?: string): RecipeField => ({
  name,
  label,
  choices,
  help,
  control: "segments",
});
const toggle = (name: string, label: string, help?: string): RecipeField => ({ name, label, help, control: "switch" });
const field = (name: string, label: string, help?: string): RecipeField => ({ name, label, help });

const evidence = segments(
  "reference_evidence",
  "Matching sites too",
  [choice("none", "Variants only"), choice("gvcf", "Also a gVCF")],
  "Also write a gVCF with reference evidence for joint analysis. The variant VCF stays unchanged."
);
const alignmentFormat = segments(
  "format",
  "Output",
  [choice("BAM", "BAM"), choice("CRAM", "CRAM")],
  "CRAM needs the exact reference to open again."
);
const tableFormat = segments("table_format", "Table format", [choice("tsv", "TSV"), choice("parquet", "Parquet")]);
const region = field("region", "Region", "Leave blank for the whole input, or enter coordinates such as chr1:101–200.");
const panelRegion = field(
  "region",
  "Region",
  "Choose coordinates such as chr1:101-200. If you also use a panel, the region restricts which parts of it are included."
);
const ref = field("ref", "Reference", "Use a matching local FASTA or the reference library.");
const targetReference = field("ref", "Target reference", "Choose an installed FASTA or browse an allowed folder.");
const aligner = field("aligner", "Aligner", "Auto chooses a local aligner for the read type and reference.");
const faster = toggle(
  "fast",
  "Faster preset",
  "Switches to bwa-mem3’s faster preset. Its alignments differ from BWA’s."
);
const yScope = segments(
  "y_scope",
  "Y-chromosome scope",
  [choice("primary", "Primary chromosome"), choice("associated", "Also associated contigs")],
  "Associated contigs depend on the verified reference."
);

export const scoreChoices = [
  choice("gnomad", "gnomAD frequencies", "Observed allele frequencies in reference populations."),
  choice("revel", "REVEL", "A prediction for missense changes."),
  choice("alphamissense", "AlphaMissense", "A model of how missense changes may affect proteins."),
  choice("cadd", "CADD", "An integrated prediction of a variant’s potential impact."),
  choice("spliceai", "SpliceAI", "A prediction of changes to RNA splicing."),
  choice("gerp", "GERP++ conservation", "Evolutionary constraint at a position."),
  choice("phylop", "phyloP conservation", "Conservation or acceleration across species."),
] as const;

const chainSteps = [
  choice("clinvar", "ClinVar", "Classifications that laboratories and researchers have submitted."),
  ...scoreChoices,
  choice("vep", "VEP", "Genes, transcripts and predicted consequences."),
  choice("pharmgkb", "PharmGKB", "Published drug-response annotations."),
  choice("regulatory", "Regulatory annotation", "Local regulatory tracks."),
];
const gtexExport = choice("gtex", "Export GTEx associations last", "Writes a separate TSV after the VCF steps.");
const scoreCaveat =
  "Population frequency describes observations. Prediction and conservation scores do not establish whether a variant causes disease.";
const chainOptions = [
  region,
  field("bed", "BED panel", "Use a local BED file instead of the region field."),
  toggle("continue_on_error", "Continue on error", "Keep successful annotations and report failed or skipped steps."),
  toggle("keep_intermediates", "Keep intermediates", "Keep intermediate VCFs after a successful chain."),
  toggle("to_table", "Also export a variant table"),
  tableFormat,
];

export const combinedScores: Recipe = {
  action: "Annotate",
  output: "One annotated VCF",
  topic: "health",
  summary: "Add population frequencies and prediction scores to a copy of your VCF.",
  lesson: "Choose the sources to combine. The local annotation chain carries the columns from one track into the next.",
  caveat: scoreCaveat,
  rows: [
    {
      name: "annotations",
      label: "Which scores?",
      control: "checklist",
      choices: scoreChoices,
      help: "Select one or more local annotation sources.",
    },
    ...chainOptions.slice(2, 4),
  ],
};

const recipe = (action: string, output: string, lesson: string, ...rows: Recipe["rows"]): Recipe => ({
  action,
  output,
  summary: lesson.split(/(?<=\.)\s+(?=[A-Z])/u, 1)[0],
  lesson,
  rows,
});

const pgsTraits = [
  choice("height", "Height"),
  choice("cad", "Coronary artery disease"),
  choice("t2d", "Type 2 diabetes"),
  choice("ldl-cholesterol", "LDL cholesterol"),
  choice("triglycerides", "Triglycerides"),
  choice("stroke", "Stroke"),
  choice("breast-cancer", "Breast cancer"),
  choice("prostate-cancer", "Prostate cancer"),
  choice("lung-cancer", "Lung cancer"),
  choice("thyroid-cancer", "Thyroid cancer"),
  choice("bmi", "Body mass index"),
];

// Layout and explanation only. The live operation remains the authority for accepted values and defaults.
export const recipes: Readonly<Record<CatalogOperation, Recipe>> = {
  realign: {
    action: "Start realign",
    output: "Realigned BAM or CRAM",
    topic: "reference",
    more: "Aligner and resources",
    summary: "Map an aligned genome to a different reference, keeping the original file.",
    lesson:
      "Realigning once to the build your downstream tools expect lets you use the same coordinates throughout an analysis.",
    rows: [targetReference, alignmentFormat, aligner, faster],
  },
  align: {
    action: "Start aligning",
    output: "Aligned BAM or CRAM",
    topic: "sequencing",
    more: "Aligner and resources",
    summary: "Map raw reads to a reference genome. Your FASTQ files stay as they are.",
    lesson:
      "Use Read 2 for paired-end data. For single-end reads, leave it blank. A matching reference anchors reads to genome coordinates.",
    rows: [
      targetReference,
      alignmentFormat,
      aligner,
      faster,
      field("sample", "Sample name", "Written to the read group of the new alignment."),
    ],
  },
  "vcf/call": {
    action: "Call variants",
    output: "Variant calls (VCF)",
    topic: "variants",
    more: "Resources",
    summary: "Find differences from the reference in an aligned BAM or CRAM.",
    lesson:
      "Choose which changes to call. If your lab already provided a suitable VCF, you can annotate that instead of calling variants again.",
    rows: [
      {
        name: "types",
        label: "What to call",
        control: "checklist",
        help: "Choose one or more types of changes to look for.",
        choices: [
          choice("snp", "SNPs", "Single-letter changes."),
          choice("indel", "Indels", "Small insertions and deletions."),
          choice("sv", "Structural variants", "Larger changes such as deletions or rearrangements."),
          choice("cnv", "Copy-number changes", "Gains and losses inferred from sequencing evidence."),
        ],
      },
      region,
      segments(
        "reference_evidence",
        "Small-variant output",
        [choice("none", "Variant VCFs"), choice("gvcf", "gVCF for SNPs and indels")],
        "A gVCF adds reference evidence and replaces the separate SNP and indel VCFs."
      ),
      toggle(
        "merge",
        "One merged VCF",
        "Combine selected variant types in one output instead of writing a VCF for each type."
      ),
    ],
  },
  "vcf/deepvariant": {
    action: "Start DeepVariant",
    output: "Small-variant calls (VCF)",
    topic: "variants",
    dryRun: true,
    summary: "Call SNPs and small insertions and deletions with a DeepVariant model matched to your reads.",
    lesson:
      "DeepVariant classifies evidence from aligned reads. Choosing the right model matters: exomes, whole genomes and long reads are not interchangeable.",
    rows: [
      toggle("gpu", "Use the GPU", "Check inputs to validate accelerator and tool support."),
      {
        name: "model_type",
        label: "Model",
        control: "select",
        unset: "Automatic",
        help: "Detects ONT reads and Ultima flow data; otherwise uses WGS. Choose PacBio HiFi or Exome (WES) explicitly for HiFi/CCS reads or exomes.",
        choices: [
          choice("WGS", "Whole genome (WGS)"),
          choice("WES", "Exome (WES)"),
          choice("PACBIO", "PacBio HiFi"),
          choice("HYBRID_PACBIO_ILLUMINA", "PacBio + Illumina"),
          choice("ULTIMA", "Ultima"),
          choice("ONT_R104", "Nanopore R10.4.1"),
        ],
      },
      region,
      evidence,
    ],
  },
  "vep/run": {
    action: "Annotate with VEP",
    output: "Annotated variants",
    topic: "health",
    summary: "Label variants with genes, transcripts and predicted consequences using Variant Effect Predictor.",
    lesson:
      "Consequences describe changes to the sequence, not whether they cause disease. The selected engine and build need a matching local cache.",
    rows: [
      segments(
        "engine",
        "Engine",
        [choice("ensembl", "Ensembl VEP"), choice("vep-rs", "vep-rs")],
        "Use the engine that matches your installed annotation cache."
      ),
      field(
        "vep_cache",
        "Local annotation cache",
        "Check inputs to resolve and validate the cache for the selected engine and assembly."
      ),
      segments(
        "preset",
        "What to add",
        [choice("everything", "Everything"), choice("fast", "Fast")],
        "Fast omits some annotations, including population frequencies and HGVS names."
      ),
      segments(
        "format",
        "Output",
        [choice("vcf", "VCF"), choice("tab", "Table"), choice("json", "JSON")],
        "Choose VCF for downstream variant tools, or export the annotations as a table or JSON."
      ),
    ],
  },
  "vcf/table": {
    action: "Make the table",
    output: "Variant table and optional SQLite index",
    topic: "variants",
    summary: "Turn variant calls and annotations into a table you can search by gene, rsID or region.",
    lesson:
      "The table has one row per alternate allele. The in-app reader needs the saved SQLite index. The table reflects input calls, not a diagnosis.",
    rows: [
      { ...tableFormat, label: "Format" },
      toggle("no_sqlite", "Only the table", "Skip building the SQLite index used by the in-app reader."),
      field("sample", "VCF sample", "Choose the exact column name when there is more than one sample."),
      panelRegion,
      field("gene", "Gene"),
    ],
  },
  report: {
    action: "Make the report",
    output: "Personal report and evidence tables",
    topic: "health",
    summary: "Collect results already saved for a sample into one report.",
    lesson:
      "Choose a named VCF or a workspace with saved results. A section with no evidence is not a negative finding.",
    rows: [
      {
        name: "gene_list",
        label: "Health genes",
        control: "suggest",
        choices: [choice("acmg-sf-3.3", "ACMG SF v3.3"), choice("acmg-sf-3.2", "ACMG SF v3.2")],
        help: "Choose an installed list or enter a local TSV or BED path for the ClinVar section.",
      },
      { ...tableFormat, label: "Findings table" },
    ],
  },
  "vcf/trio": {
    action: "Analyse the trio",
    output: "Candidate inheritance findings",
    topic: "variants",
    summary: "Compare a child’s variants with both parents to find candidate inheritance patterns.",
    lesson:
      "The files need a shared build and enough calls to compare. For a joint VCF, use the same file for all three roles and name the samples in More options.",
    sourceRoles: { proband: "Child", mother: "Mother", father: "Father" },
    rows: [
      segments("mode", "Inheritance pattern", [
        choice("denovo", "New in the child"),
        choice("recessive", "Recessive"),
        choice("comphet", "Compound het."),
        choice("all", "All"),
      ]),
      region,
      "min_depth",
      "proband_sex",
    ],
  },
  "vcf/chain-annotate": {
    action: "Run chain",
    output: "One annotated VCF",
    topic: "health",
    title: "Annotation recipe",
    dryRun: true,
    bedScope: true,
    summary: "Run annotations in order on one VCF, carrying added columns from one step into the next.",
    lesson:
      "Check that the data for each step are installed. Continue on error and Keep intermediates apply to the entire chain.",
    rows: [
      {
        name: "annotations",
        label: "Steps, in order",
        control: "ordered",
        choices: chainSteps,
        finalExport: gtexExport,
      },
      field("region", "Region", "Annotate the whole input, enter genomic coordinates, or choose a BED panel."),
      ...chainOptions.slice(1),
    ],
  },
  "vcf/acmg": {
    action: "Classify for research",
    output: "Research classifications",
    topic: "health",
    summary: "Explore fastVEP’s automated ACMG/AMP research classifications for a vep-rs-annotated VCF.",
    lesson:
      "Requires a GRCh38 VCF annotated with vep-rs and matching local fastVEP resources. A plain VCF or Ensembl VEP output does not contain the required evidence.",
    caveat:
      "Requires a vep-rs-annotated VCF. Do not use automated classifications for diagnosis, treatment or reproductive decisions.",
    rows: [
      toggle("research_acmg", "I understand this is for research only"),
      segments(
        "site_data",
        "gnomAD and SpliceAI evidence",
        [
          choice("auto", "Automatic (offline)"),
          choice("library", "Installed library"),
          { value: "per-run", label: "Per-run remote lookups", disabled: true },
        ],
        "Per-run lookups are unavailable in Next. They would send this sample’s variant positions to Google Cloud Storage and Ensembl."
      ),
    ],
  },

  "qc/ancestry": recipe(
    "Estimate ancestry",
    "Ancestry proportions",
    "Proportions compare markers with reference populations. They are estimates, not nationality or family-tree evidence.",
    "build",
    "sample",
    "bootstrap"
  ),
  "vcf/annotate": recipe(
    "Copy annotations",
    "Annotated VCF",
    "Use a local indexed annotation source on the same reference coordinates. Tabular sources need a column mapping.",
    field("ann_vcf", "Annotation source"),
    field("cols", "Columns to copy")
  ),
  basecall: recipe(
    "Basecall reads",
    "Basecalled reads",
    "Basecalling decodes stored Nanopore signal. Match the installed model to the way the sample was sequenced.",
    "input",
    field("model", "Basecalling model"),
    "modified_bases",
    "device"
  ),
  "analyze/batch-gen": recipe(
    "Generate batch file",
    "Sample batch file",
    "Build a list of input samples without starting their analysis. Check the batch before using it.",
    "directory",
    "output"
  ),
  "vcf/callability": recipe(
    "Check gene callability",
    "Gene callability table",
    "Callability from a VCF measures recorded evidence; absence of a variant is not evidence that every base was tested.",
    "gene_list",
    "panel",
    "exons",
    "sample"
  ),
  "info/chip": recipe(
    "Identify chip",
    "DNA-test chip facts",
    "Marker overlap suggests a chip revision. DNA-test files do not cover the whole genome.",
    "detailed",
    "list_revisions"
  ),
  "extract/region": recipe(
    "Extract chromosome set",
    "Extracted chromosome files",
    "Select the chromosome set and the formats you need. The original alignment stays in place.",
    segments("target", "Chromosomes", [
      choice("mt", "Mitochondrial"),
      choice("y", "Y"),
      choice("ymt", "Y + mitochondrial"),
      choice("autox", "1–22 + X"),
    ]),
    {
      name: "formats",
      label: "Output formats",
      control: "checklist",
      choices: [
        choice("bam", "BAM", "Aligned reads."),
        choice("vcf", "VCF", "Called variants."),
        choice("fasta", "FASTA", "Consensus sequence."),
      ],
    },
    yScope
  ),
  "extract/y-mt-extract": recipe(
    "Extract Y and mtDNA",
    "Y and mitochondrial files",
    "Extracts Y and mitochondrial data from the same alignment.",
    yScope
  ),
  "vcf/clair3": recipe(
    "Start Clair3",
    "Small-variant calls (VCF)",
    "The trained model must match the long-read platform and sequencing chemistry.",
    "model",
    region,
    evidence,
    "gpu"
  ),
  "vcf/clinvar": {
    ...recipe(
      "Annotate with ClinVar",
      "ClinVar-annotated VCF",
      "ClinVar records submitted interpretations. Review the date, evidence and any conflict between submissions.",
      field("clinvar_file", "Local ClinVar data"),
      "sample",
      "annotation_only"
    ),
    summary: "Add reported ClinVar classifications and supporting evidence to a copy of your VCF.",
    topic: "health",
    caveat: "Not a diagnosis. ClinVar entries can disagree or be out of date.",
  },
  "vcf/cnv": recipe(
    "Call copy-number changes",
    "Copy-number calls (VCF)",
    "Read depth gives evidence for extra or missing copies. The baseline and reference affect the calls.",
    region,
    field("ploidy", "Baseline copies")
  ),
  "analyze/comprehensive": {
    ...recipe(
      "Start sample analysis",
      "Sample analysis results",
      "A pipeline combines separate tools and their records. Consult each result’s method and warnings.",
      "vcf_inputs",
      "sample",
      "skip_calling"
    ),
    title: "Sample analysis recipe",
    dryRun: true,
  },
  "vcf/to-fasta": recipe(
    "Build consensus",
    "Consensus FASTA",
    "A consensus combines the reference with called alleles. Choose how to represent sites without usable calls.",
    region,
    "sample",
    segments("haplotype", "Apply alleles", [
      choice("iupac", "IUPAC"),
      choice("alt", "All alternate alleles"),
      choice("1", "Haplotype 1"),
      choice("2", "Haplotype 2"),
    ]),
    segments("uncalled", "Uncalled positions", [
      choice("auto", "Automatic"),
      choice("n", "Write N"),
      choice("ref", "Reference base"),
    ]),
    "mask"
  ),
  "qc/contamination": recipe(
    "Check contamination",
    "Contamination estimate",
    "This model looks for a mixture of reads; it does not identify a contaminant or its source.",
    segments(
      "sites",
      "Marker panel",
      [choice("100k", "100k"), choice("10k", "10k")],
      "The smaller panel is faster but has noisier estimates."
    ),
    "svd_prefix"
  ),
  "bam/to-cram": recipe(
    "Make CRAM",
    "CRAM and index",
    "CRAM uses a reference to compress aligned reads. Keep the matching reference.",
    ref,
    region,
    "gene",
    segments("cram_version", "CRAM version", undefined, "Version 3.0 is the compatibility default.")
  ),
  "bam/to-bam": recipe(
    "Make BAM",
    "BAM and index",
    "Convert without changing the genome build. Decoding CRAM may need its original reference.",
    ref,
    region,
    "gene"
  ),
  "bam/to-ubam": recipe(
    "Make unaligned BAM",
    "Unaligned BAM",
    "An unaligned BAM stores reads and qualities without their mapping coordinates.",
    "r1",
    "r2",
    "sample",
    "library",
    "platform"
  ),
  "bam/unalign": recipe(
    "Extract FASTQ",
    "FASTQ reads",
    "FASTQ stores reads and qualities rather than coordinates. Choose a subset only if you do not need all reads.",
    "se",
    region,
    "gene"
  ),
  "info/coverage-sample": recipe(
    "Estimate coverage",
    "Sampled coverage estimate",
    "Sampled windows give a quick estimate and can miss local gaps. Use detailed coverage for an interval-level view.",
    region,
    tableFormat
  ),
  "info/calculate-coverage": {
    ...recipe(
      "Calculate coverage",
      "Coverage table",
      "Depth counts reads supporting positions; breadth measures how much of a target is covered.",
      "with_bins",
      field("region", "Region", "Use the whole alignment or enter a region that contains all your BED targets."),
      "by",
      field(
        "min_depth",
        "Depth threshold for targets",
        "Flag targets whose average coverage is below this many reads."
      ),
      tableFormat
    ),
    summary: "Measure how deeply and how evenly reads cover the genome or a set of targets.",
  },
  "raw/to-fasta": recipe(
    "Encode diploid FASTA",
    "Diploid consensus FASTA",
    "The diploid encoding retains both alleles where represented. It is not a standard phased assembly.",
    "output",
    region,
    "sample",
    "uncalled",
    "compress"
  ),
  "raw/from-fasta": recipe(
    "Decode diploid FASTA",
    "Variant calls (VCF)",
    "Decode a compatible diploid FASTA against its reference, retaining no-call information where requested.",
    "input",
    "output",
    "sample",
    "emit_nocall_blocks"
  ),
  info: recipe(
    "Inspect file",
    "Alignment file facts",
    "Header facts can identify a reference but do not by themselves prove the whole file is intact.",
    "detailed",
    "cache"
  ),
  "bam/identify": recipe(
    "Identify reference",
    "Reference identity evidence",
    "An exact reference match needs verified sequence evidence; a build label alone does not establish an alias."
  ),
  "fastq/info": recipe(
    "Inspect FASTQ",
    "FASTQ file facts",
    "Read counts and length summaries describe what is in the file, not alignment quality."
  ),
  "vcf/info": recipe(
    "Inspect VCF",
    "Variant file facts",
    "Samples and fields in the header describe the callset’s structure, not the validity of individual calls."
  ),
  "vcf/filter": recipe(
    "Filter a copy",
    "Filtered VCF",
    "Keep variants by region, gene or expression without altering the input. A quality filter is not clinical evidence.",
    panelRegion,
    "gene",
    field("expr", "Include expression"),
    "exclude_near_gaps"
  ),
  "vcf/freebayes": recipe(
    "Call with FreeBayes",
    "Small-variant calls (VCF)",
    "FreeBayes infers variants from read-supported haplotypes. Different callers can disagree.",
    region,
    "qc_min_depth"
  ),
  "vcf/gatk": recipe(
    "Call with GATK",
    "Small-variant calls (VCF)",
    "HaplotypeCaller assembles candidate haplotypes from reads. Select a gVCF if downstream joint calling needs reference evidence.",
    region,
    evidence,
    "scatter",
    "gpu"
  ),
  "info/gene": recipe(
    "Look up gene",
    "Gene summary",
    "A gene page can summarize local coverage and calls. Missing information is not a negative finding.",
    "gene",
    "build",
    "sample",
    "export"
  ),
  "vcf/impute": recipe(
    "Impute genotypes",
    "Imputed variants",
    "Imputed genotypes are inferred from a reference panel rather than directly observed.",
    field("input", "Aligned reads"),
    field("vcf_input", "Genotype VCF"),
    "chromosomes",
    "sample",
    "min_gp",
    "min_info"
  ),
  "bam/merge": recipe(
    "Merge alignments",
    "Merged alignment",
    "Merge compatible read files aligned to the same reference. Preserve read groups so downstream tools can distinguish sources.",
    "output",
    toggle("cram", "Write CRAM"),
    "attach_rg",
    "sample"
  ),
  "vcf/merge": recipe(
    "Merge variant calls",
    "Merged VCF",
    "Match reference coordinates first. Missing calls can remain missing even when both files cover the region.",
    field("extra_vcf", "Other variant files"),
    "sample",
    "output"
  ),
  "methylation/pileup": recipe(
    "Summarize methylation",
    "Methylation table",
    "Requires reads with modification evidence. The result describes signal at covered sites, not a diagnosis.",
    region,
    segments("context", "Target cytosines", [choice("cpg", "CpG sites"), choice("all", "All cytosines")]),
    "hydroxymethyl",
    "combine_strands",
    tableFormat
  ),
  microarray: {
    ...recipe(
      "Make DNA-test files",
      "Selected DNA-test exports",
      "DNA-test exports retain only the markers represented by the chosen format. Review the saved file before sharing it anywhere.",
      {
        name: "formats",
        label: "Which files?",
        control: "checklist",
        editList: "Other format IDs",
        help: "These files are written locally. WGS Extract does not upload them to these services.",
        choices: [
          ...destinations
            .filter(({ key }) => key !== "myheritage")
            .map(({ key, name, description }) => choice(key, name, description)),
          ...chips.map(({ value, name }) => choice(value, name)),
          choice("aadr_1240k", "AADR 1240K (research)", "Research panel in PLINK and EIGENSTRAT formats."),
        ],
      },
      "strand_ambiguous",
      "min_gq",
      "min_dp",
      "call_reasons",
      tableFormat
    ),
    summary: "Export selected markers in formats used by DNA-test services, without uploading them.",
  },
  "lineage/mt-haplogroup": recipe(
    "Find mtDNA haplogroup",
    "Maternal haplogroup evidence",
    "Mitochondrial DNA traces one maternal line. Low coverage or ambiguous markers can limit the result.",
    "tree",
    "sample",
    "contamination"
  ),
  "extract/mito-fasta": recipe(
    "Make mitochondrial FASTA",
    "Mitochondrial FASTA",
    "A mitochondrial consensus represents usable base evidence; consult coverage for uncertain positions."
  ),
  "extract/mito-vcf": recipe(
    "Call mitochondrial variants",
    "Mitochondrial VCF",
    "Mitochondrial calls cover one genome compartment, not the rest of the chromosomes."
  ),
  "extract/mt-bam": recipe(
    "Extract mitochondrial reads",
    "Mitochondrial BAM",
    "This keeps mitochondrial alignments without making new calls."
  ),
  "qc/multiqc": recipe(
    "Build quality report",
    "MultiQC HTML report",
    "MultiQC summarizes existing tool reports. It does not rerun checks on the original samples.",
    field("input", "Report, manifest or folder"),
    "force"
  ),
  "qc/multiqc-metrics": recipe(
    "Summarize quality metrics",
    "Combined metrics",
    "Read metrics from existing reports; missing tools mean missing metrics, not passing checks.",
    field("input", "Result manifest or folder")
  ),
  "panel/audit": recipe(
    "Audit research panel",
    "Research panel audit",
    "The audit describes what the available evidence can assess. It is not clinical screening.",
    "panel",
    "gvcf",
    "build",
    "sample",
    "research_panel",
    tableFormat
  ),
  "panel/bed": recipe(
    "Build panel BED",
    "Gene-panel BED",
    "BED intervals depend on the selected reference build and any chosen padding.",
    "genes",
    "gene_file",
    "panel",
    "presets",
    "build",
    "pad_kb"
  ),
  "pet-align": recipe(
    "Align pet reads",
    "Dog or cat alignment",
    "Use the species-matched reference; human coordinates do not apply.",
    "species",
    "r1",
    "r2",
    alignmentFormat
  ),
  "score/pgs": {
    ...recipe(
      "Calculate scores",
      "Polygenic score results",
      "Interpret a score only in the population and method context in which it was validated. It is not a diagnosis.",
      {
        name: "trait",
        label: "Trait",
        control: "select",
        unset: "Choose a curated trait",
        choices: pgsTraits,
        help: "Choose from the built-in list. This does not check whether its weights are cached.",
      },
      "pgs_id",
      "scoring_file",
      "build",
      "sample",
      "min_match"
    ),
    summary: "Calculate a research score from selected variants and a scoring file for the same reference build.",
    caveat:
      "This tool stays offline. A Catalog score needs weights already cached for the selected build, or you can choose a local scoring file.",
  },
  "vcf/pharmcat": recipe(
    "Run PharmCAT",
    "Drug-response research report",
    "Drug-response annotations depend on covered alleles and the interpretation source. Do not use this report to change medication.",
    "sample",
    "alignment",
    "outside_call"
  ),
  "vcf/pharmgkb": recipe(
    "Annotate drug response",
    "Drug-response annotations",
    "Published associations are evidence links, not instructions about medication.",
    field("pharmgkb_file", "Local PharmGKB data")
  ),
  "vcf/phase": recipe(
    "Phase variants",
    "Phased VCF and optional tagged reads",
    "Phasing groups variants observed on the same chromosome; gaps in supporting reads can split blocks.",
    "vcf_input",
    "sample",
    "phaser",
    region,
    "haplotag"
  ),
  "qc/fastqc": recipe(
    "Run FastQC",
    "Read-quality report",
    "FastQC flags patterns to inspect; a warning is not automatically a sequencing failure.",
    "r2",
    "multiqc"
  ),
  "qc/fastp": recipe(
    "Run fastp",
    "Read-quality and processing results",
    "Use the read pair from the same sequencing run. Check the report before using the processed reads.",
    "r1",
    "r2"
  ),
  "extract/bam-subset": recipe(
    "Make read subset",
    "Smaller alignment",
    "A random subset is useful for quick trials. Reduced evidence can change coverage and variant calls.",
    field("fraction", "Fraction to keep"),
    region,
    "gene"
  ),
  "extract/custom": {
    ...recipe(
      "Extract region",
      "Regional alignment",
      "Use coordinates on the source reference or a gene name resolved for that build.",
      field("region", "Region", "Choose chromosomes, a gene, or coordinates on the source reference."),
      "gene"
    ),
    wholeRegion: false,
  },
  "qc/relate": {
    ...recipe(
      "Compare samples",
      "Relatedness estimates",
      "Genetic relatedness estimates are not proof of an exact family relationship. Review coverage and overlap.",
      "sites",
      "ped",
      "ancestry",
      tableFormat
    ),
    summary: "Compare local DNA files to estimate relatedness and help spot possible sample swaps.",
  },
  "repair/ftdna-bam": recipe(
    "Repair a copy",
    "Repaired alignment",
    "Repair the known FamilyTreeDNA file issue in a new copy. Keep the original for comparison.",
    "output"
  ),
  "repair/ftdna-vcf": recipe(
    "Repair a copy",
    "Repaired VCF",
    "Repair the known FamilyTreeDNA file issue without replacing the input.",
    "output"
  ),
  "sample/show": recipe(
    "Read sample facts",
    "Current sample facts",
    "See the facts used for downstream workflows. A configured override is not a new inference.",
    "workspace"
  ),
  "sample/set": recipe(
    "Save sample facts",
    "Updated sample facts",
    "Set an explicit fact only when you have better evidence than the inferred value.",
    "workspace",
    "sex",
    "platform"
  ),
  "sample/unset": recipe(
    "Clear overrides",
    "Updated sample facts",
    "Remove selected overrides so normal inference can apply again.",
    "workspace",
    "sex",
    "platform"
  ),
  "sign/create": recipe(
    "Create checksums",
    "Checksum manifest",
    "A checksum detects changes to a file; it does not establish who created it.",
    "output"
  ),
  "sign/verify": recipe(
    "Verify files",
    "Verification result",
    "Compare files with a trusted manifest. A valid signature also needs a trusted key or signer.",
    "manifest",
    "signature",
    "public_key",
    "allowed_signers"
  ),
  "bam/sort": recipe(
    "Sort and index",
    "Sorted alignment and index",
    "Coordinate order and an index let tools open individual regions efficiently.",
    region,
    "gene"
  ),
  "bam/index": recipe(
    "Build alignment index",
    "Alignment index",
    "An index points to records in a coordinate-sorted file without copying them."
  ),
  "bam/unsort": recipe(
    "Make unsorted copy",
    "Unsorted alignment",
    "Choose this only when the downstream workflow needs an unsorted copy."
  ),
  "bam/unindex": recipe(
    "Remove alignment index",
    "Index removal",
    "Removing an index does not change the read records, but many tools will need the index rebuilt."
  ),
  "vcf/index": recipe(
    "Build variant index",
    "Variant index",
    "A region index requires a suitably compressed and sorted variant file."
  ),
  "vcf/bgzf": recipe(
    "Compress VCF",
    "BGZF-compressed VCF",
    "Block compression supports random access once the result is indexed.",
    "output"
  ),
  "ref/index": recipe(
    "Index reference FASTA",
    "FASTA indexes and sequence dictionary",
    "Writes the FASTA sidecars and aligner index beside the reference.",
    "ref"
  ),
  "vcf/sv": recipe(
    "Call structural variants",
    "Structural-variant calls",
    "Choose a caller suitable for the sequencing technology. Different callers capture different classes of changes.",
    "caller",
    region,
    "tandem_repeats"
  ),
  "vcf/sv-freq": recipe(
    "Annotate frequencies",
    "Annotated structural variants",
    "Frequency matches depend on similarity of coordinates and size; they do not prove the calls are identical.",
    "gnomad_sv_file",
    "gnomad_lr_file",
    "min_overlap",
    "max_distance",
    "min_size_similarity"
  ),
  "typing/hla": recipe(
    "Type HLA",
    "HLA allele calls",
    "Closely related alleles can be hard to distinguish; use the reported evidence and resolution.",
    "hla_index"
  ),
  "typing/cyp2d6": recipe(
    "Type CYP2D6",
    "CYP2D6 allele calls",
    "This locus has complex copy-number and sequence changes. Research calls are not prescribing advice."
  ),
  "typing/smn": recipe(
    "Type SMN",
    "SMN copy estimates",
    "Nearly identical sequences complicate copy inference. The result is not a clinical test."
  ),
  "typing/str": recipe(
    "Type repeats",
    "Repeat calls",
    "The caller tests the supplied loci and cannot distinguish every repeat length.",
    "caller",
    "catalog",
    "catalog_format",
    "loci",
    tableFormat
  ),
  "extract/unmapped": recipe(
    "Extract unmapped reads",
    "Unmapped read files",
    "Reads can remain unmapped for many reasons, including quality and gaps in a reference. This operation only extracts them.",
    "fastq"
  ),
  "qc/vcf": recipe(
    "Summarize VCF quality",
    "Variant quality summary",
    "Call counts and genotype statistics help you spot anomalies; one metric cannot establish callset quality."
  ),
  "extract/ydna-bam": recipe(
    "Extract Y reads",
    "Y-chromosome alignment",
    "Y-chromosome coverage and reference choice affect the usefulness of the extract.",
    yScope,
    "poz"
  ),
  "extract/ydna-vcf": recipe(
    "Call Y variants",
    "Y-chromosome VCF",
    "This calls variants supported by the Y reads, not a haplogroup by itself.",
    yScope,
    "ybrowse"
  ),
  "lineage/y-haplogroup": recipe(
    "Find Y haplogroup",
    "Paternal haplogroup evidence",
    "Y markers trace one paternal line. Tree version and missing markers affect the resolution.",
    "tree",
    "build",
    "sample",
    "min_reads"
  ),
  "lineage/y-str": recipe(
    "Read Y-STR markers",
    "Y-STR marker results",
    "The panel identifies which markers were attempted. Do not treat incomplete calls as a complete profile.",
    field("input", "Alignment", "Choose a BAM or CRAM to read the markers from."),
    "panel",
    "build",
    "min_reads",
    "min_fraction"
  ),
  "vcf/gnomad": recipe(
    "Annotate gnomAD",
    "VCF with population frequencies",
    scoreCaveat,
    "gnomad_file",
    "max_af",
    "sample"
  ),
  "vcf/revel": recipe("Annotate REVEL", "VCF with REVEL predictions", scoreCaveat, "revel_file", "min_score"),
  "vcf/alphamissense": recipe(
    "Annotate AlphaMissense",
    "VCF with AlphaMissense predictions",
    scoreCaveat,
    "am_file",
    "min_score"
  ),
  "vcf/cadd": recipe("Annotate CADD", "VCF with CADD scores", scoreCaveat, "cadd_file", "cadd_indel_file", "min_score"),
  "vcf/spliceai": recipe("Annotate SpliceAI", "VCF with SpliceAI predictions", scoreCaveat, "spliceai_file"),
  "vcf/gerp": recipe("Annotate GERP++", "VCF with GERP++ annotations", scoreCaveat, "gerp_file", "min_score"),
  "vcf/phylop": recipe("Annotate phyloP", "VCF with phyloP annotations", scoreCaveat, "phylop_file", "min_score"),
};
