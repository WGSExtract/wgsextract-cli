import type { RecipeField } from "./recipe-data.ts";

type FieldCopy = readonly [label: string, help?: string];
const copy: Readonly<Record<string, FieldCopy>> = {
  alignment: [
    "Matching alignment",
    "Use an indexed BAM or CRAM from the same sample. It replaces any companion gVCF as the reference evidence.",
  ],
  allowed_signers: ["Trusted signers", "Choose an OpenSSH allowed-signers file and enter the signer’s identity."],
  am_file: ["Local AlphaMissense data", "Choose an AlphaMissense VCF for this reference build."],
  ancestry: [
    "Also estimate ancestry",
    "Estimate the 1000 Genomes superpopulation using the installed labelled sketches.",
  ],
  ann_vcf: ["Annotation source", "Choose an indexed VCF or a tabular annotation file on the same reference."],
  annotation_only: ["Skip sample confidence outputs", "Still write the ClinVar annotations."],
  annotations: ["Steps, in order", "Each step adds to the VCF before the next step starts."],
  attach_rg: ["Name read groups after their files", "Rename read groups even when the input files already have them."],
  bootstrap: ["Resampling runs", "Used to estimate 95% intervals. Enter zero to skip them."],
  build: ["Reference build", "Choose the build used by your coordinates."],
  by: ["Target regions (BED)", "Measure coverage per BED interval instead of reporting depth bands."],
  cache: ["Save inspection metrics", "Save these metrics so later inspections can reuse them."],
  cadd_file: ["Local CADD data", "Choose the whole-genome CADD score table for single-letter variants."],
  cadd_indel_file: ["Local CADD data for indels", "Choose the separate CADD table for insertions and deletions."],
  call_reasons: ["Explain blanks", "Also write a separate table describing why markers were left blank."],
  caller: ["Caller", "Choose a caller supported by the read technology or the selected locus catalog."],
  catalog: ["Repeat catalog", "Choose a local file that describes which repeat loci to inspect."],
  catalog_format: ["Catalog format", "Choose how to read a BED repeat catalog whose format is ambiguous."],
  chromosomes: ["Chromosomes", "Leave blank to use all installed chromosomes."],
  clinvar_file: ["Local ClinVar data", "Leave blank to use the matching installed release."],
  cols: ["Columns to copy", "For a tabular source, specify which columns contain coordinates and annotations."],
  combine_strands: [
    "Combine both CpG strands",
    "Sum each CpG into one row. This is not available when targeting all cytosines.",
  ],
  compress: ["Compress the FASTA", "Write a compressed, indexed diploid FASTA instead of a plain indexed file."],
  contamination: [
    "Check for contamination",
    "Also run haplocheck. A variant file needs mitochondrial allele fractions for this check.",
  ],
  cram: ["Write CRAM", "Write CRAM instead of BAM. Keep the matching reference to read the result."],
  detailed: [
    "Include detailed file facts",
    "Inspect file contents and indexes rather than reporting basic facts only.",
  ],
  device: ["Compute device", "Choose the CPU or a supported accelerator."],
  directory: ["Sample folder", "Scan this folder and its subfolders to make the batch list."],
  emit_nocall_blocks: [
    "Write no-call blocks",
    "Record unread stretches explicitly in the gVCF instead of leaving coverage gaps.",
  ],
  engine: ["Engine", "The matching local cache must use this engine and reference build."],
  exclude_near_gaps: [
    "Skip calls near reference gaps",
    "Skip variants in or near gaps using the saved reference gap data.",
  ],
  exons: [
    "Exon model TSV path",
    "Choose a TSV path to override the bundled exon model. Leave blank to use the default for this build.",
  ],
  export: [
    "Findings to export",
    "Also write the gene’s variants as a TSV, either all rows or only rows matching one filter.",
  ],
  expr: ["Include expression", "Keep calls that match a bcftools expression, such as QUAL >= 30."],
  extra_vcf: ["Other variant files", "Use calls from the same sample on the same reference build."],
  fastq: ["Also write FASTQ", "Also write unmapped read pairs, single-end reads and singletons as FASTQ files."],
  force: ["Replace an existing report", "Allow the new MultiQC report to replace an earlier one."],
  format: ["Output format", "Choose the file format for the result."],
  formats: ["Output formats", "Choose whether to save aligned reads, variant calls or a consensus sequence."],
  fraction: ["Fraction to keep", "Enter a fraction between 0 and 1, such as 0.1 for 10%."],
  gene: ["Gene symbol", "Enter a gene symbol, such as BRCA1, for the matching reference build."],
  gene_file: ["Gene list file", "Choose a file containing the gene symbols to include."],
  gene_list: ["Gene list", "Choose a built-in ACMG list or supply a local gene TSV or BED file."],
  genes: ["Gene symbols", "Enter the genes to include."],
  gerp_file: ["Local GERP++ data", "Choose a GERP++ conservation bigWig for this build."],
  gnomad_file: ["Local gnomAD data", "Choose a local gnomAD sites VCF or allele-frequency table."],
  gnomad_lr_file: [
    "Long-read frequency data",
    "Choose the local gnomAD long-read frequency table, or use the library’s GRCh38 table.",
  ],
  gnomad_sv_file: [
    "Structural-variant frequency data",
    "Choose a local gnomAD structural-variant table, or use the installed library’s table.",
  ],
  gpu: ["Use the GPU", "Check inputs to see whether the selected caller and local accelerator can run together."],
  gvcf: ["Matching gVCF", "Reference blocks can show which positions were assessed."],
  haplotag: ["Also export haplotype-tagged reads", "Save a separate BAM or CRAM with haplotype and phase-block tags."],
  haplotype: [
    "Apply alleles",
    "Use IUPAC letters for mixed bases or apply alternate alleles. Choosing a haplotype uses the corresponding allele; an unphased call does not determine phase.",
  ],
  hla_index: [
    "Local HLA index",
    "Choose a T1K allele index or leave blank to use the reference library’s installed copy.",
  ],
  hydroxymethyl: [
    "Include hydroxymethylation",
    "Also report 5hmC from a compatible Nanopore model, overriding the configured setting.",
  ],
  input: ["Input file", "Choose the local source this recipe should read."],
  inputs: ["Input files", "Add each local source you want to compare or combine."],
  library: ["Read-group library name", "Set the library name in the new output read group."],
  list_revisions: ["List possible chip revisions", "Show the chip releases and templates known to this tool."],
  loci: ["Repeat loci", "Limit the run to selected catalog loci."],
  manifest: ["Checksum manifest", "Choose the saved SHA256SUMS file to verify."],
  mask: ["Mask intervals with N", "Replace the bases in these BED intervals with N."],
  max_af: [
    "Frequency cutoff for a rare-variant file",
    "Also write variants rarer than this gnomAD frequency or absent from gnomAD, with confidence labels. The annotated VCF keeps all calls.",
  ],
  max_distance: ["Maximum breakpoint distance", "An insertion must be within this many bases of a catalog breakpoint."],
  min_depth: ["Minimum depth", "When using BAM or CRAM, require at least this many reads for each trio member."],
  min_dp: ["Minimum read depth", "Leave a marker blank when it has fewer supporting reads."],
  min_fraction: [
    "Minimum supporting read fraction",
    "The fraction of spanning reads that must agree on a marker’s repeat count.",
  ],
  min_gp: ["Minimum genotype probability", "Leave imputed genotypes below this probability blank."],
  min_gq: ["Minimum genotype quality", "Leave low-confidence genotypes blank."],
  min_info: ["Minimum cohort imputation quality", "Use only for a multi-sample cohort."],
  min_match: [
    "Minimum matched fraction",
    "Enter a fraction from 0 to 1. Below it, the tool does not report a percentile.",
  ],
  min_overlap: [
    "Minimum interval overlap",
    "Both intervals must meet this overlap fraction when matching deletions, duplications or inversions of the same type.",
  ],
  min_reads: ["Minimum supporting reads", "Require at least this many supporting reads for a marker."],
  min_score: [
    "Score cutoff for an extra variant file",
    "Also write the calls at or above this score in a separate file.",
  ],
  min_size_similarity: [
    "Minimum size similarity",
    "Require this size similarity when matching an insertion to the catalog.",
  ],
  mode: ["Inheritance pattern", "Choose which inheritance patterns to look for in the trio."],
  model: ["Model", "Use a local model for the same basecaller. An explicit choice overrides the configured model."],
  modified_bases: ["Modified bases", "Choose which base modifications to detect."],
  mother_sample: ["Mother’s VCF sample"],
  multiqc: [
    "Also build a MultiQC report",
    "Combine reports for both reads, replacing any earlier MultiQC report in the output folder.",
  ],
  output: ["Save as", "Choose a separate output file, or leave blank to use the usual name."],
  outside_call: ["Existing gene calls", "Add compatible calls from a separate gene-typing run."],
  pad_kb: ["Padding around targets (kb)", "Expand each side of the target by this many kilobases."],
  panel: ["Panel", "Choose a WGS Extract panel file containing the genes to use."],
  paths: ["Files to include", "Choose files or folders. Files inside chosen folders are included."],
  ped: ["Pedigree file", "Optionally compare the estimates with known family roles."],
  pgs_id: ["PGS Catalog ID", "Enter one ID, such as PGS000018."],
  pgs_ids: ["PGS Catalog IDs", "Enter one score ID per line to run a batch."],
  pharmgkb_file: ["Local PharmGKB data", "Choose a local PharmGKB variant or data file."],
  phaser: ["Phasing tool", "LongPhase is for Nanopore and PacBio reads. WhatsHap can phase other supported reads."],
  phylop_file: ["Local phyloP data", "Choose a phyloP bigWig, table or VCF for this build."],
  platform: ["Sequencing platform", "Choose the platform that generated these reads."],
  ploidy: ["Baseline copies", "Enter the expected number of copies to use as the Delly baseline."],
  poz: [
    "Restrict reads to bundled Y marker regions",
    "Use only Y reads overlapping the bundled CombBED, McDonald and Poznik region union.",
  ],
  presets: ["Gene-list presets", "Add genes from one or more bundled lists."],
  proband_sample: ["Child’s VCF sample"],
  proband_sex: [
    "Child’s sex for ploidy",
    "When calling from reads, this sets X-chromosome ploidy. Leave blank to infer it.",
  ],
  public_key: ["Trusted public key", "Choose the signer’s OpenSSH public key."],
  qc_min_depth: ["Warn below this depth", "Use zero to turn off the depth warning."],
  r1: ["Read 1", "Choose the first FASTQ file."],
  r2: ["Read 2", "For paired reads, choose the matching second FASTQ file."],
  research_acmg: ["I understand this is for research only", "Required before checking inputs."],
  research_panel: [
    "I understand this is a research audit",
    "The audit describes research evidence and is not a diagnosis.",
  ],
  revel_file: ["Local REVEL data", "Choose a local REVEL TSV or VCF for this build."],
  sample: ["Sample name", "For a multi-sample variant file, enter the exact header name."],
  scatter: [
    "Scatter Ultima flow-mode calling",
    "Opt in to parallel intervals for Ultima flow mode. This can change genotypes and annotations even away from interval boundaries.",
  ],
  scoring_file: [
    "Local scoring file",
    "Choose a scoring TSV or TSV.gz for the selected build instead of a Catalog score.",
  ],
  se: [
    "Unpaired FASTQ file name",
    "Name the output file for reads without a mate. A bare name goes in the output folder.",
  ],
  sex: ["Sex for ploidy", "Set the sample fact for this workspace or for the selected input alone."],
  signature: ["Signature file", "Choose the saved signature. By default, look beside the manifest."],
  sites: ["Marker panel", "Choose a marker VCF for this build instead of the installed Somalier panel."],
  skip_calling: [
    "Skip variant calling",
    "Without existing variant files, run the alignment metrics and lineage steps only.",
  ],
  species: ["Species", "Choose the species whose reference should be used for alignment."],
  spliceai_file: ["Local SpliceAI data", "Choose a local SpliceAI VCF for the matching reference build."],
  strand_ambiguous: ["A/T and C/G markers", "The strand of these markers cannot be determined from the alleles alone."],
  svd_prefix: [
    "Local marker model",
    "Choose a custom VerifyBamID2 resource prefix, or use the installed marker model for this build.",
  ],
  table_format: ["Table format", "Choose a plain-text TSV or a columnar Parquet table."],
  tandem_repeats: [
    "Tandem-repeat intervals (BED)",
    "Add a local tandem-repeat BED when using a compatible long-read caller.",
  ],
  target: ["Chromosomes", "Choose the chromosome set to extract from the alignment."],
  to_table: ["Also export a searchable variant table", "Save both a variant table and a SQLite database."],
  tree: ["Reference tree", "Choose the tree used to name the lineage."],
  uncalled: [
    "Uncalled positions",
    "Choose how to show missing calls. Automatic writes N for gVCF input and the reference base for variant-only VCF input.",
  ],
  vcf_input: [
    "Variant file",
    "Choose a local variant file. If you also select variants in Input file, this field takes precedence.",
  ],
  vcf_inputs: ["Existing variant files", "Use existing calls instead of calling variants again."],
  with_bins: [
    "Depth bands",
    "Show how many non-N bases have 0, 1–3, 4–7, or 8 or more reads instead of the standard coverage table. This cannot be combined with target regions.",
  ],
  workspace: ["Sample workspace", "Choose the folder holding this sample’s saved facts."],
  ybrowse: [
    "Call YBrowse targets only",
    "Use the installed YBrowse SNP targets and allele annotations instead of calling across the whole Y scope.",
  ],
  father_sample: ["Father’s VCF sample"],
};

const lineageBuild: FieldCopy = ["Reference build override", "Leave blank to use the detected build."];
const byOperation: Readonly<Record<string, Readonly<Record<string, FieldCopy>>>> = {
  align: {
    r1: [
      "Read 1",
      "Choose the first FASTQ, or a supported long-read or Ultima input. Use Realign for short-read alignments.",
    ],
  },
  "bam/merge": {
    sample: [
      "Output read-group sample (SM)",
      "Use this sample name for every output read group. Set it if the input files use different names for the same person.",
    ],
    inputs: ["Input files", "Choose two or more coordinate-sorted BAM or CRAM files on the same reference."],
  },
  "bam/to-ubam": {
    sample: [
      "Output read-group sample (SM)",
      "Set the sample name in a new output read group for FASTQ input or alignments that lack read groups.",
    ],
    input: ["Input file", "Choose an aligned BAM or CRAM instead of selecting FASTQ reads."],
  },
  "bam/unalign": {
    r1: ["Read 1 FASTQ filename", "A bare name goes in the output folder."],
    r2: ["Read 2 FASTQ filename", "A bare name goes in the output folder."],
  },
  basecall: {
    input: ["Input file", "Choose a POD5 file or a folder of POD5 files."],
    model: ["Basecalling model", "Choose a Dorado model or local model folder for the run’s chemistry."],
  },
  "info/calculate-coverage": {
    table_format: [
      "Table format",
      "Choose the format of the depth bands or target table. For standard coverage, choosing a format also saves chromosome and quality summaries.",
    ],
  },
  "info/coverage-sample": {
    table_format: ["Table format", "Choose a format to also save the per-chromosome table and quality summaries."],
  },
  "info/chip": { detailed: ["Include detailed file facts", "Summarize calls by chromosome and save an HTML report."] },
  "lineage/y-haplogroup": { build: lineageBuild },
  "lineage/y-str": { build: lineageBuild },
  "methylation/pileup": {
    input: ["Input file", "Choose a coordinate-sorted, indexed BAM or CRAM with base-modification tags."],
    context: [
      "Target cytosines",
      "Choose CpG sites or all cytosines. An explicit choice overrides the configured setting.",
    ],
    table_format: ["Table format", "Parquet also saves the individual sites in a separate Parquet file."],
  },
  microarray: {
    table_format: ["Table format", "Choose a format to also save each marker’s coordinates and genotype as a table."],
  },
  "qc/multiqc": {
    input: ["Report, manifest or folder", "Choose a report or result manifest, or a folder to search for them."],
  },
  "qc/multiqc-metrics": {
    input: ["Result manifest or folder", "Choose a result manifest, or a folder to search for manifests."],
  },
  "raw/from-fasta": { sample: ["Output VCF sample name", "Name the genotype column written to the output VCF."] },
  "ref/index": { ref: ["Reference FASTA", "Choose the FASTA file to index. The index files are saved alongside it."] },
  "sample/set": {
    sex: ["Sample sex", "Set this fact for the sample workspace, or for the chosen input when no workspace is given."],
  },
  "sample/unset": {
    sex: ["Clear the saved sex override", "Remove the saved sex without changing the source file."],
    platform: [
      "Clear the saved sequencing platform override",
      "Remove the saved platform without changing the source file.",
    ],
  },
  "score/pgs": {
    input: [
      "Input file",
      "Choose a VCF or gVCF. If it contains more than one sample, enter the exact sample name below.",
    ],
    build: ["Reference build", "The build of the variant file and the scoring weights must match."],
  },
  "vcf/chain-annotate": {
    table_format: ["Table format", "Choose the format used when you also export a variant table."],
  },
  "vcf/impute": {
    vcf_input: [
      "Genotype VCF",
      "Use a genotype-only VCF, such as DNA-test chip calls, instead of an aligned BAM or CRAM.",
    ],
  },
  "vcf/phase": { vcf_input: ["Variant file", "Choose calls to phase together with the aligned reads above."] },
  "vcf/trio": {
    proband: ["Child", "Choose the child’s VCF or alignment. This overrides any alternative child input."],
    mother: ["Mother", "Choose the mother’s file. Use variant files for all three roles, or alignments for all three."],
    father: ["Father", "Choose the father’s file. Use variant files for all three roles, or alignments for all three."],
  },
  "vep/run": {
    input: [
      "Input file",
      "Choose variants, aligned reads, or a folder containing those files. Earlier VEP outputs are skipped.",
    ],
  },
};

export function withRecipeCopy(row: RecipeField, op?: string): RecipeField {
  const [label, help] = (op && byOperation[op]?.[row.name]) || copy[row.name] || [];
  return { ...row, label: row.label ?? label, help: row.help ?? help };
}

const choiceLabels: Readonly<Record<string, string>> = {
  auto: "Automatic",
  bam: "BAM",
  cram: "CRAM",
  fasta: "FASTA",
  fastq: "FASTQ",
  vcf: "VCF",
  tsv: "TSV",
  parquet: "Parquet",
  json: "JSON",
  hg19: "GRCh37",
  hg38: "GRCh38",
  t2t: "T2T-CHM13",
  delly: "Delly",
  sniffles: "Sniffles",
  whatshap: "WhatsHap",
  longphase: "LongPhase",
  expansionhunter: "ExpansionHunter",
  strkit: "STRkit",
  ont: "Nanopore",
  pacbio: "PacBio",
  illumina: "Illumina",
  ultima: "Ultima",
  dnbseq: "DNBSEQ",
  "no-call": "Leave blank",
  "clinvar-plp": "ClinVar pathogenic or likely pathogenic",
  "acmg-plp": "ACMG pathogenic or likely pathogenic",
  "rare-damaging": "Rare predicted damaging variants",
};

export function choiceLabel(value: string) {
  if (Object.hasOwn(choiceLabels, value)) return choiceLabels[value];
  if (/^[a-z][a-z]+$/.test(value)) return value[0].toUpperCase() + value.slice(1);
  return value;
}
