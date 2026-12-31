import { localizedCopy, message } from "../locale.ts";

// Maps every API enum token to its catalog key. Unknown values fail closed in choiceLabel().
export const choiceLabels: Readonly<Record<string, string>> = {
  // Sequencing platforms
  illumina: "next.data.recipe.illumina",
  ILLUMINA: "next.data.recipe.illumina",
  illumina8: "next.data.choice.illumina8",
  rta3: "next.data.choice.rta3",
  dnbseq: "next.data.recipe.dnbseq",
  DNBSEQ: "next.data.recipe.dnbseq",
  ultima: "next.data.recipe.ultima",
  ULTIMA: "next.data.recipe.ultima",
  pacbio: "next.data.recipe.pacbio",
  PACBIO: "next.data.recipe.pacbio",
  hifi: "next.data.recipe.pacbio-hifi",
  clr: "next.data.choice.pacbio-clr",
  ont: "next.data.recipe.nanopore",
  ONT: "next.data.recipe.nanopore",
  nanopore: "next.data.recipe.nanopore",
  ELEMENT: "next.data.choice.element",
  IONTORRENT: "next.data.choice.ion-torrent",
  LS454: "next.data.choice.roche-454",
  SOLID: "next.data.choice.solid",
  CAPILLARY: "next.data.choice.capillary",

  // Reference builds & assemblies
  "36": "next.data.recipe.ncbi36",
  hg18: "next.data.recipe.ncbi36",
  "37": "next.data.recipe.grch37",
  GRCh37: "next.data.recipe.grch37",
  grch37: "next.data.recipe.grch37",
  hg19: "next.data.recipe.grch37",
  hg37: "next.data.recipe.grch37",
  "38": "next.data.recipe.grch38",
  GRCh38: "next.data.recipe.grch38",
  grch38: "next.data.recipe.grch38",
  hg38: "next.data.recipe.grch38",
  t2t: "next.data.recipe.t2t-chm13",
  CHM13: "next.data.recipe.t2t-chm13",
  chm13: "next.data.recipe.t2t-chm13",
  "T2T-CHM13v2.0": "next.data.recipe.t2t-chm13-v2",
  "CHM13v2.0": "next.data.recipe.t2t-chm13-v2",
  "chm13v2.0": "next.data.recipe.t2t-chm13-v2",
  chm13v2: "next.data.recipe.t2t-chm13-v2",
  T2Tv2: "next.data.recipe.t2t-chm13-v2",
  t2tv2: "next.data.recipe.t2t-chm13-v2",
  "T2Tv2.0": "next.data.recipe.t2t-chm13-v2",
  "t2tv2.0": "next.data.recipe.t2t-chm13-v2",
  T2Tv20: "next.data.recipe.t2t-chm13-v2",
  t2tv20: "next.data.recipe.t2t-chm13-v2",
  hs37: "next.data.choice.hs37",
  hs37d5: "next.data.choice.hs37d5",
  hs38: "next.data.choice.hs38",
  hs38d1: "next.data.choice.hs38d1",
  hs38d1v0: "next.data.choice.hs38d1v0",
  hs38dh: "next.data.choice.hs38dh",
  hs38DH: "next.data.choice.hs38dh",

  // File & table formats
  generic: "next.data.recipe.vcf-standard-repair",
  ftdna: "next.data.recipe.vcf-ftdna-repair",
  bam: "next.data.recipe.bam",
  BAM: "next.data.recipe.bam",
  cram: "next.data.recipe.cram",
  CRAM: "next.data.recipe.cram",
  fasta: "next.data.recipe.fasta",
  fastq: "next.data.recipe.fastq",
  ubam: "next.data.convert.unaligned-bam",
  vcf: "next.data.recipe.vcf",
  gvcf: "next.data.choice.gvcf",
  tsv: "next.data.recipe.tsv",
  parquet: "next.data.recipe.parquet",
  json: "next.data.recipe.json",
  tab: "next.data.recipe.table",

  // Aligners, callers, phasers, engines
  bwa: "next.data.choice.bwa",
  "bwa-mem2": "next.data.choice.bwa-mem2",
  "bwa-mem3": "next.data.choice.bwa-mem3",
  minimap2: "next.data.choice.minimap2",
  pbmm2: "next.data.choice.pbmm2",
  bonefish: "next.data.choice.bonefish",
  delly: "next.data.recipe.delly",
  cnvpytor: "next.data.choice.cnvpytor",
  spectre: "next.data.choice.spectre",
  sniffles: "next.data.recipe.sniffles",
  pbsv: "next.data.choice.pbsv",
  whatshap: "next.data.recipe.whatshap",
  longphase: "next.data.recipe.longphase",
  expansionhunter: "next.data.recipe.expansionhunter",
  longtr: "next.data.choice.longtr",
  strkit: "next.data.recipe.strkit",
  ensembl: "next.data.recipe.ensembl-vep",
  "vep-rs": "next.data.recipe.vep-rs",
  deepvariant: "next.data.catalog.deepvariant",
  gatk: "next.data.catalog.gatk-haplotypecaller",
  clair3: "next.data.catalog.clair3",
  freebayes: "next.data.catalog.freebayes",
  bcftools: "next.data.choice.bcftools",
  variantqc: "next.data.file-catalog.discvrseq-variantqc",
  granite: "next.data.file-catalog.granite-qc",

  // DeepVariant models
  WGS: "next.data.recipe.whole-genome-wgs",
  WES: "next.data.recipe.exome-wes",
  HYBRID_PACBIO_ILLUMINA: "next.data.recipe.pacbio-illumina",
  ONT_R104: "next.data.recipe.nanopore-r10",

  // Presets & profiles
  sr: "next.data.choice.short-reads",
  lr: "next.data.choice.long-reads",
  "map-pb": "next.data.choice.map-pb",
  "map-hifi": "next.data.choice.map-hifi",
  "map-ont": "next.data.choice.map-ont",
  ccs: "next.data.choice.ccs",
  subread: "next.data.choice.subread",
  everything: "next.data.recipe.everything",
  fast: "next.data.recipe.fast",
  default: "next.data.choice.default",
  archive: "next.data.choice.archive",
  calling: "next.data.choice.calling",
  promoters: "next.data.choice.promoters",
  "cpg-islands": "next.data.choice.cpg-islands",
  "imprinted-dmrs": "next.data.choice.imprinted-dmrs",

  // Gene panel presets
  "acmg-sf": "next.data.choice.acmg-sf",
  autoimmune: "next.data.choice.autoimmune",
  cardiac: "next.data.choice.cardiac",
  hla: "next.data.choice.hla",
  pharmacogenes: "next.data.choice.pharmacogenes",

  // Inheritance & comparison modes
  denovo: "next.data.recipe.new-in-the-child",
  recessive: "next.data.recipe.recessive",
  comphet: "next.data.recipe.compound-het",
  all: "next.data.recipe.all",
  concordance: "next.data.choice.concordance",
  shared: "next.data.choice.shared",
  unique: "next.data.choice.unique",

  // Sex, species, strand, conflict, quirks, uncalled, haplotype, targets
  male: "next.data.choice.male",
  Male: "next.data.choice.male",
  M: "next.data.choice.male",
  female: "next.data.choice.female",
  Female: "next.data.choice.female",
  F: "next.data.choice.female",
  U: "next.data.choice.unknown",
  human: "next.data.choice.human",
  dog: "next.data.choice.dog",
  cat: "next.data.choice.cat",
  keep: "next.data.choice.keep",
  "no-call": "next.data.recipe.leave-blank",
  nocall: "next.data.recipe.leave-blank",
  priority: "next.data.recipe.use-first-call",
  majority: "next.data.recipe.use-majority-call",
  corrected: "next.data.choice.corrected",
  vendor: "next.data.choice.vendor",
  n: "next.data.recipe.write-n",
  ref: "next.data.recipe.reference-base",
  iupac: "next.data.recipe.iupac",
  alt: "next.data.recipe.all-alternate-alleles",
  cpg: "next.data.choice.cpg",
  primary: "next.data.recipe.primary-chromosome",
  associated: "next.data.recipe.also-associated-contigs",
  mt: "next.data.recipe.mitochondrial",
  y: "next.data.recipe.y",
  ymt: "next.data.recipe.y-mitochondrial",
  autox: "next.data.recipe.x",

  // Export, VCF types, trees, Y-STR panels, marker counts
  "clinvar-plp": "next.data.recipe.clinvar-pathogenic-or-likely-pathogenic",
  "acmg-plp": "next.data.recipe.acmg-pathogenic-or-likely-pathogenic",
  "rare-damaging": "next.data.recipe.rare-predicted-damaging-variants",
  "snp-indel": "next.data.choice.snp-indel",
  sv: "next.data.recipe.structural-variants",
  cnv: "next.data.recipe.copy-number-changes",
  "mitotree-rcrs": "next.data.choice.mitotree-rcrs",
  "phylotree-fu-rcrs": "next.data.choice.phylotree-fu-rcrs",
  "phylotree-rcrs": "next.data.choice.phylotree-rcrs",
  "yfull-mtree-rcrs": "next.data.choice.yfull-mtree-rcrs",
  PPY23: "next.data.choice.ppy23",
  YfilerPlus: "next.data.choice.yfiler-plus",
  "Y-12": "next.data.choice.y-12",
  "Y-25": "next.data.choice.y-25",
  "Y-37": "next.data.choice.y-37",
  "Y-67": "next.data.choice.y-67",
  "Y-111": "next.data.choice.y-111",
  "10k": "next.data.recipe.k-2",
  "100k": "next.data.recipe.k",

  // General, network, transfer, library layout, origin
  auto: "next.data.recipe.automatic",
  none: "next.data.choice.none",
  off: "next.data.choice.off",
  low: "next.data.choice.low",
  full: "next.data.choice.full",
  library: "next.data.recipe.installed-library",
  "per-run": "next.data.recipe.per-run-remote-lookups",
  https: "next.data.choice.https",
  aspera: "next.data.choice.aspera",
  ebi: "next.data.choice.mirror-ebi",
  uk: "next.data.choice.mirror-uk",
  genome: "next.data.choice.genome",
  microarray: "next.data.choice.microarray",
  alignment: "next.data.choice.alignment",
  other: "next.data.choice.other",
  "single-tester": "next.data.choice.single-tester",
  "multi-tester": "next.data.choice.multi-tester",
  "subfolders-per-tester": "next.data.choice.subfolders-per-tester",
  mixed: "next.data.choice.mixed",
  "top-lab-subfolders-generated": "next.data.choice.top-lab-subfolders-generated",
  screen: "next.data.choice.screen",

  // Pipeline steps & verifiable resources
  align: "next.data.choice.step-align",
  alphamissense: "next.data.recipe.alphamissense",
  annotate: "next.data.recipe.annotate",
  cadd: "next.data.recipe.cadd",
  call_variants: "next.data.choice.step-call-variants",
  clinvar: "next.data.recipe.clinvar",
  discovery: "next.data.choice.step-discovery",
  extract: "next.data.choice.step-extract",
  gerp: "next.data.recipe.gerp-conservation",
  gnomad: "next.data.recipe.gnomad-frequencies",
  gtex: "next.data.choice.step-gtex",
  indel: "next.data.recipe.indels",
  index: "next.data.choice.step-index",
  info: "next.data.choice.step-info",
  make_examples: "next.data.choice.step-make-examples",
  "mt-haplogroup": "next.data.catalog.mtdna-haplogroup",
  pharmgkb: "next.data.recipe.pharmgkb",
  phylop: "next.data.recipe.phylop-conservation",
  postprocess_variants: "next.data.choice.step-postprocess-variants",
  regulatory: "next.data.recipe.regulatory-annotation",
  revel: "next.data.recipe.revel",
  // Ancestral Roots painting levels
  continental: "next.guided.ancestry.continental",
  subcontinental: "next.guided.ancestry.paintSubcontinental",
  regions: "next.guided.ancestry.regions",
  select: "next.data.choice.step-select",
  snp: "next.data.recipe.snps",
  spliceai: "next.data.recipe.spliceai",
  stage_reads: "next.data.choice.step-stage-reads",
  trim: "next.data.choice.step-trim",
  vep: "next.data.recipe.vep",
  "y-haplogroup": "next.data.catalog.y-haplogroup",
  aadr: "next.data.choice.resource-aadr",
  "acmg-data": "next.jobs.task.refAcmgData",
  ancestry: "next.data.choice.resource-ancestry",
  bootstrap: "next.data.choice.resource-bootstrap",
  cytobands: "next.jobs.task.refCytobands",
  dbsnp: "next.data.choice.resource-dbsnp",
  "gene-map": "next.data.choice.resource-gene-map",
  "gnomad-sv": "next.jobs.task.refGnomadSv",
  haplogrep: "next.jobs.task.refHaplogrep",
  imputation: "next.jobs.task.refImputation",
  "microarray-targets": "next.data.choice.resource-microarray-targets",
  mitoleaf: "next.jobs.task.refMitoleaf",
  pgs: "next.data.choice.resource-pgs",
  extended: "next.data.choice.ystr-extended",
  somalier: "next.jobs.task.refSomalier",
  ybrowse: "next.data.choice.resource-ybrowse",
  yleaf: "next.jobs.task.refYleaf",
};

export interface ChoiceLabelContext {
  op?: string;
  field?: string;
}

// Operation- and field-specific overrides for enum tokens whose meaning narrows
// in one operation (for example, qc/vcf --engine bcftools runs bcftools stats,
// whereas call/small --caller bcftools runs mpileup/call).
const contextualChoiceLabels: Readonly<Record<string, Readonly<Record<string, Readonly<Record<string, string>>>>>> = {
  "consensus/hfasta": {
    het_policy: {
      alt: "next.data.choice.het-alt",
    },
  },
  "lineage/y": {
    engine: {
      yleaf: "next.data.choice.yleaf-scoring",
      callysnps: "next.data.choice.callysnps-scoring",
      "clade-finder": "next.data.choice.clade-finder-scoring",
    },
  },
  "qc/vcf": {
    engine: {
      bcftools: "next.data.choice.bcftools-stats",
    },
  },
};

const numericVersion = /^\d+(?:\.\d+)*$/;

function choiceLabelKey(value: string, context?: ChoiceLabelContext): string | undefined {
  const { op, field } = context ?? {};
  if (op && field && Object.hasOwn(contextualChoiceLabels, op)) {
    const byField = contextualChoiceLabels[op];
    if (byField && Object.hasOwn(byField, field)) {
      const byValue = byField[field];
      if (byValue && Object.hasOwn(byValue, value)) return byValue[value];
    }
  }
  return Object.hasOwn(choiceLabels, value) ? choiceLabels[value] : undefined;
}

export function hasChoiceLabel(value: string, context?: ChoiceLabelContext): boolean {
  return choiceLabelKey(value, context) !== undefined || numericVersion.test(value);
}

export function choiceLabel(value: string, context?: ChoiceLabelContext): string {
  const key = choiceLabelKey(value, context);
  if (key !== undefined) return localizedCopy(key);
  if (numericVersion.test(value)) return value;
  return message("next.tools.unknownOption");
}
