// Navigation only. Operation availability, fields and defaults come from the server.
import { fileTools } from "./file-catalog.ts";

export interface ToolLink {
  slug: string;
  label: string;
  group: string;
  ops: readonly string[];
  keywords?: string;
}

const entries = [
  {
    slug: "realign",
    label: "Realign",
    ops: ["realign"],
    group: "Align",
    keywords: "bwa bwa-mem2 bwa-mem3 minimap2 reference build",
  },
  {
    slug: "align",
    label: "Align FASTQ",
    ops: ["align"],
    group: "Align",
    keywords: "fastq bwa bwa-mem2 bwa-mem3 minimap2",
  },
  {
    slug: "ancestry-proportions",
    label: "Ancestry proportions",
    ops: ["qc/ancestry"],
    group: "Lineage",
    keywords: "admixture k7 k12 hgdp populations",
  },
  { slug: "annotate-vcf", label: "Copy annotation columns", ops: ["vcf/annotate"], group: "Annotate" },
  { slug: "annotation-chain", label: "Annotation chain", ops: ["vcf/chain-annotate"], group: "Annotate" },
  { slug: "basecall", label: "Basecall Nanopore signal", ops: ["basecall"], group: "Long reads" },
  { slug: "batch-file", label: "Prepare a sample batch", ops: ["analyze/batch-gen"], group: "Reports" },
  {
    slug: "call-variants",
    label: "Variant calling",
    ops: ["vcf/call"],
    group: "Call variants",
    keywords: "bcftools vcf snp indel delly sv cnv",
  },
  { slug: "callability", label: "VCF gene callability", ops: ["vcf/callability"], group: "Quality" },
  {
    slug: "chip-info",
    label: "Identify a DNA-test chip",
    ops: ["info/chip"],
    group: "Quality",
    keywords: "microarray vendor revision raw data",
  },
  {
    slug: "chromosome-set",
    label: "Chromosome sets",
    ops: ["extract/region", "extract/y-mt-extract"],
    group: "Extract",
  },
  {
    slug: "clair3",
    label: "Clair3",
    ops: ["vcf/clair3"],
    group: "Call variants",
    keywords: "nanopore pacbio long read",
  },
  {
    slug: "clinvar",
    label: "ClinVar",
    ops: ["vcf/clinvar"],
    group: "Annotate",
    keywords: "pathogenic benign clinical significance health",
  },
  {
    slug: "cnv",
    label: "Copy-number changes",
    ops: ["vcf/cnv"],
    group: "Call variants",
    keywords: "cnv delly copy number",
  },
  {
    slug: "comprehensive",
    label: "Whole-sample analysis",
    ops: ["analyze/comprehensive"],
    group: "Reports",
    keywords: "comprehensive pipeline significant haplogroups",
  },
  { slug: "consensus", label: "Consensus sequence", ops: ["vcf/to-fasta"], group: "Extract" },
  {
    slug: "contamination",
    label: "Contamination",
    ops: ["qc/contamination"],
    group: "Quality",
    keywords: "verifybamid2 freemix",
  },
  {
    slug: "convert-format",
    label: "Convert format",
    ops: ["bam/to-cram", "bam/to-bam", "bam/to-ubam", "bam/unalign"],
    group: "Files",
  },
  {
    slug: "coverage-sample",
    label: "Quick coverage estimate",
    ops: ["info/coverage-sample"],
    group: "Quality",
    keywords: "breadth depth sample windows",
  },
  {
    slug: "coverage",
    label: "Detailed Coverage",
    ops: ["info/calculate-coverage"],
    group: "Quality",
    keywords: "depth breadth bins targets bed",
  },
  {
    slug: "deepvariant",
    label: "DeepVariant",
    ops: ["vcf/deepvariant"],
    group: "Call variants",
    keywords: "google deep learning",
  },
  {
    slug: "diploid-consensus",
    label: "Diploid consensus FASTA (.dfna)",
    ops: ["raw/to-fasta", "raw/from-fasta"],
    group: "Extract",
  },
  {
    slug: "file-info",
    label: "File info & reference",
    ops: ["info", "bam/identify", "fastq/info", "vcf/info", "info/chip"],
    group: "Quality",
    keywords: "identify integrity header md5",
  },
  { slug: "filter-vcf", label: "Filter variants", ops: ["vcf/filter"], group: "Annotate" },
  {
    slug: "freebayes",
    label: "FreeBayes",
    ops: ["vcf/freebayes"],
    group: "Call variants",
    keywords: "haplotype bayesian",
  },
  { slug: "gatk", label: "GATK HaplotypeCaller", ops: ["vcf/gatk"], group: "Call variants", keywords: "broad java" },
  { slug: "gene", label: "Gene page", ops: ["info/gene"], group: "Quality" },
  {
    slug: "impute",
    label: "Imputation",
    ops: ["vcf/impute"],
    group: "Call variants",
    keywords: "glimpse beagle low pass kit",
  },
  { slug: "merge-reads", label: "Merge read files", ops: ["bam/merge"], group: "Files" },
  { slug: "merge-vcf", label: "Merge variant calls", ops: ["vcf/merge"], group: "Files" },
  {
    slug: "methylation",
    label: "Methylation",
    ops: ["methylation/pileup"],
    group: "Reports",
    keywords: "5mc 5hmc cpg modkit epigenetics nanopore",
  },
  { slug: "microarray", label: "DNA-test files", ops: ["microarray"], group: "Extract" },
  {
    slug: "mt-haplogroup",
    label: "mtDNA haplogroup",
    ops: ["lineage/mt-haplogroup"],
    group: "Lineage",
    keywords: "haplogrep phylotree mitotree maternal",
  },
  {
    slug: "mtdna",
    label: "Mitochondrial DNA",
    ops: ["extract/mito-fasta", "extract/mito-vcf", "extract/mt-bam"],
    group: "Extract",
    keywords: "mtdna fasta yfull mitochondria",
  },
  { slug: "multiqc", label: "Combined quality report", ops: ["qc/multiqc", "qc/multiqc-metrics"], group: "Quality" },
  { slug: "panel-audit", label: "Research panel audit", ops: ["panel/audit"], group: "Reports" },
  { slug: "panel-bed", label: "Gene-panel BED", ops: ["panel/bed"], group: "Long reads" },
  { slug: "pet-align", label: "Dog or cat genome", ops: ["pet-align"], group: "Align" },
  {
    slug: "pgs",
    label: "Polygenic scores",
    ops: ["score/pgs"],
    group: "Reports",
    keywords: "prs pgs catalog trait risk",
  },
  {
    slug: "pharmacogenomics",
    label: "Pharmacogenomics",
    ops: ["vcf/pharmcat"],
    group: "Annotate",
    keywords: "pharmcat medicines drugs cpic cyp2c19",
  },
  { slug: "pharmgkb", label: "Drug-response annotations", ops: ["vcf/pharmgkb"], group: "Annotate" },
  {
    slug: "phase",
    label: "Phase variants",
    ops: ["vcf/phase"],
    group: "Call variants",
    keywords: "whatshap longphase haplotag",
  },
  {
    slug: "read-quality",
    label: "Read quality",
    ops: ["qc/fastqc", "qc/fastp"],
    group: "Quality",
    keywords: "fastqc fastp multiqc adapters",
  },
  { slug: "read-subset", label: "Random read subset", ops: ["extract/bam-subset"], group: "Extract" },
  {
    slug: "region",
    label: "Region or gene",
    ops: ["extract/custom"],
    group: "Extract",
    keywords: "gene brca bam subset",
  },
  {
    slug: "relatedness",
    label: "Relatedness",
    ops: ["qc/relate"],
    group: "Quality",
    keywords: "somalier family sample swap kinship",
  },
  {
    slug: "repair-ftdna",
    label: "Repair FamilyTreeDNA files",
    ops: ["repair/ftdna-bam", "repair/ftdna-vcf"],
    group: "Files",
    keywords: "ftdna gatk filter",
  },
  {
    slug: "report",
    label: "Personal report",
    ops: ["report"],
    group: "Reports",
    keywords: "summary findings acmg secondary",
  },
  { slug: "research-acmg", label: "Research ACMG classes", ops: ["vcf/acmg"], group: "Annotate" },
  {
    slug: "sample-facts",
    label: "Sample facts",
    ops: ["sample/show", "sample/set", "sample/unset"],
    group: "Files",
    keywords: "overrides sex platform workspace",
  },
  {
    slug: "scores",
    label: "Frequencies and scores",
    ops: ["vcf/gnomad", "vcf/revel", "vcf/alphamissense", "vcf/cadd", "vcf/spliceai", "vcf/gerp", "vcf/phylop"],
    group: "Annotate",
  },
  {
    slug: "sign-verify",
    label: "Checksums & signatures",
    ops: ["sign/create", "sign/verify"],
    group: "Files",
    keywords: "sha256 sign verify integrity",
  },
  {
    slug: "sort-index",
    label: "Sort & index",
    ops: ["bam/sort", "bam/index", "bam/unsort", "bam/unindex", "vcf/index", "vcf/bgzf", "ref/index"],
    group: "Files",
  },
  {
    slug: "structural-variants",
    label: "Structural variants",
    ops: ["vcf/sv"],
    group: "Call variants",
    keywords: "delly sniffles pbsv large deletions",
  },
  { slug: "sv-frequency", label: "Structural-variant frequencies", ops: ["vcf/sv-freq"], group: "Annotate" },
  {
    slug: "trio",
    label: "Family trio",
    ops: ["vcf/trio"],
    group: "Call variants",
    keywords: "de novo recessive compound heterozygous parents",
  },
  {
    slug: "typing",
    label: "Gene typing",
    ops: ["typing/hla", "typing/cyp2d6", "typing/smn", "typing/str"],
    group: "Annotate",
  },
  {
    slug: "unmapped",
    label: "Unmapped reads",
    ops: ["extract/unmapped"],
    group: "Extract",
    keywords: "microbiome bacteria virus kraken",
  },
  {
    slug: "variant-table",
    label: "Variant table",
    ops: ["vcf/table"],
    group: "Annotate",
    keywords: "spreadsheet sqlite tsv parquet search",
  },
  {
    slug: "vcf-quality",
    label: "VCF quality",
    ops: ["qc/vcf"],
    group: "Quality",
    keywords: "ti/tv heterozygosity stats",
  },
  {
    slug: "vep",
    label: "VEP",
    ops: ["vep/run"],
    group: "Annotate",
    keywords: "variant effect predictor consequence gene transcript ensembl vep-rs",
  },
  {
    slug: "y-chromosome",
    label: "Y chromosome",
    ops: ["extract/ydna-bam", "extract/ydna-vcf"],
    group: "Extract",
    keywords: "ydna yfull big y",
  },
  {
    slug: "y-haplogroup",
    label: "Y haplogroup",
    ops: ["lineage/y-haplogroup"],
    group: "Lineage",
    keywords: "yleaf yfull ftdna isogg paternal",
  },
  {
    slug: "y-str",
    label: "Y-STR markers",
    ops: ["lineage/y-str"],
    group: "Lineage",
    keywords: "ftdna yseq y-111 surname",
  },
] as const satisfies readonly ToolLink[];

export type MockupOperation = (typeof entries)[number]["ops"][number];
export const catalog: readonly ToolLink[] = [...entries, ...fileTools];

export const groupOrder = [
  "Files",
  "Align",
  "Long reads",
  "Call variants",
  "Quality",
  "Annotate",
  "Reports",
  "Extract",
  "Lineage",
];
const pageOrder: Record<string, string[]> = {
  Files: [
    "convert-format",
    "sort-index",
    "merge-reads",
    "merge-fastq",
    "split-fastq",
    "merge-vcf",
    "gvcf-to-vcf",
    "unindex-vcf",
    "liftover-raw",
    "merge-raw",
    "repair-ftdna",
    "sample-facts",
    "sign-verify",
  ],
  "Call variants": [
    "call-variants",
    "deepvariant",
    "gatk",
    "freebayes",
    "clair3",
    "structural-variants",
    "cnv",
    "phase",
    "trio",
    "impute",
  ],
  Quality: [
    "coverage",
    "read-quality",
    "contamination",
    "relatedness",
    "vcf-quality",
    "variantqc",
    "granite-qc",
    "compare-raw",
    "reference-n-counts",
    "gene",
    "file-info",
    "coverage-sample",
    "chip-info",
    "multiqc",
    "callability",
  ],
  Annotate: [
    "vep",
    "clinvar",
    "scores",
    "variant-table",
    "pharmacogenomics",
    "typing",
    "filter-vcf",
    "annotate-vcf",
    "annotation-chain",
    "research-acmg",
    "pharmgkb",
    "sv-frequency",
  ],
  Reports: ["report", "pgs", "methylation", "comprehensive", "batch-file", "panel-audit"],
  Extract: [
    "region",
    "mtdna",
    "y-chromosome",
    "unmapped",
    "microarray",
    "read-subset",
    "chromosome-set",
    "consensus",
    "diploid-consensus",
  ],
  Lineage: ["y-haplogroup", "mt-haplogroup", "y-str", "ancestry-proportions"],
};

export function linksInGroup(group: string, links: readonly ToolLink[]) {
  const order = pageOrder[group];
  const rank = (slug: string) => {
    const index = order?.indexOf(slug) ?? -1;
    return index < 0 ? Infinity : index;
  };
  return links.filter((item) => item.group === group).sort((a, b) => rank(a.slug) - rank(b.slug));
}

export function readerKind(op: string) {
  if (op === "vcf/table") return "variants";
  if (op === "report") return "report";
  if (catalog.find(({ slug }) => slug === "file-info")?.ops.includes(op)) return "inspection";
}

export function readerHref(op: string, receipt: string) {
  if (!readerKind(op) || !/^[A-Za-z0-9-]{1,64}$/.test(receipt)) return;
  const tool = catalog.find(({ ops }) => ops.includes(op));
  if (tool) return `#tools/${tool.slug}?${new URLSearchParams({ op, receipt })}`;
}

export const operationLabels: Record<string, string> = {
  info: "Alignment file facts",
  "bam/identify": "Identify an alignment’s reference",
  "fastq/info": "FASTQ file facts",
  "vcf/info": "Variant file facts",
  "info/chip": "DNA-test chip facts",
  "bam/sort": "Coordinate-sort and index",
  "bam/index": "Index BAM or CRAM",
  "bam/unsort": "Make an unsorted copy",
  "bam/unindex": "Remove alignment index",
  "vcf/index": "Index VCF or BCF",
  "vcf/bgzf": "Compress VCF with BGZF",
  "ref/index": "Index reference FASTA",
};
