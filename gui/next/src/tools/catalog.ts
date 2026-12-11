import { taskOnlyTools } from "../tasks/registry.ts";
import { toolTaskHref } from "../tasks/routes.ts";
import { message } from "../locale.ts";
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
    get label() {
      return message("next.data.catalog.realign");
    },
    ops: ["reads/realign"],
    group: "Align",
    keywords: "bwa bwa-mem2 bwa-mem3 minimap2 reference build",
  },
  {
    slug: "align",
    get label() {
      return message("next.data.catalog.align-fastq");
    },
    ops: ["reads/align"],
    group: "Align",
    keywords: "fastq bwa bwa-mem2 bwa-mem3 minimap2",
  },
  {
    slug: "ancestry-proportions",
    get label() {
      return message("next.data.catalog.ancestry-proportions");
    },
    ops: ["ancestry/admixture"],
    group: "Lineage",
    keywords: "admixture ancestral roots ancestry mixture k7 k12 hgdp populations",
  },
  {
    slug: "annotate-vcf",
    get label() {
      return message("next.data.catalog.copy-annotation-columns");
    },
    ops: ["annotate/custom"],
    group: "Annotate",
  },
  {
    slug: "annotation-chain",
    get label() {
      return message("next.data.catalog.annotation-chain");
    },
    ops: ["annotate/chain"],
    group: "Annotate",
  },
  {
    slug: "basecall",
    get label() {
      return message("next.data.catalog.basecall-nanopore-signal");
    },
    ops: ["reads/basecall"],
    group: "Long reads",
  },
  {
    slug: "batch-file",
    get label() {
      return message("next.data.catalog.prepare-a-sample-batch");
    },
    ops: ["analyze/batch-gen"],
    group: "Reports",
  },
  {
    slug: "call-variants",
    get label() {
      return message("next.data.catalog.variant-calling");
    },
    ops: ["call/all", "call/small"],
    group: "Call variants",
    keywords: "bcftools snp indel vcf delly sv cnv",
  },
  {
    slug: "callability",
    get label() {
      return message("next.data.catalog.vcf-gene-callability");
    },
    ops: ["health/callability"],
    group: "Quality",
  },
  {
    slug: "chip-info",
    get label() {
      return message("next.data.catalog.identify-a-dna-test-chip");
    },
    ops: ["info/chip"],
    group: "Quality",
    keywords: "microarray vendor revision raw data",
  },
  {
    slug: "chromosome-set",
    get label() {
      return message("next.data.catalog.chromosome-sets");
    },
    ops: ["extract/region"],
    group: "Extract",
    keywords: "extract & transform y mt autosomes region",
  },
  {
    slug: "clair3",
    get label() {
      return message("next.data.catalog.clair3");
    },
    ops: ["call/small"],
    group: "Call variants",
    keywords: "nanopore pacbio long read",
  },
  {
    slug: "clinvar",
    get label() {
      return message("next.data.catalog.clinvar");
    },
    ops: ["annotate/clinvar"],
    group: "Annotate",
    keywords: "pathogenic benign clinical significance health",
  },
  {
    slug: "cnv",
    get label() {
      return message("next.data.catalog.copy-number-changes");
    },
    ops: ["call/cnv"],
    group: "Call variants",
    keywords: "cnv delly copy number",
  },
  {
    slug: "comprehensive",
    get label() {
      return message("next.data.catalog.whole-sample-analysis");
    },
    ops: ["analyze/comprehensive"],
    group: "Reports",
    keywords: "workflows workflow comprehensive pipeline significant haplogroups",
  },
  {
    slug: "consensus",
    get label() {
      return message("next.data.catalog.consensus-sequence");
    },
    ops: ["consensus/apply"],
    group: "Extract",
  },
  {
    slug: "contamination",
    get label() {
      return message("next.data.catalog.contamination");
    },
    ops: ["qc/contamination"],
    group: "Quality",
    keywords: "verifybamid2 freemix",
  },
  {
    slug: "convert-format",
    get label() {
      return message("next.data.catalog.convert-format");
    },
    ops: ["bam/to-cram", "bam/to-bam", "bam/to-ubam", "bam/unalign"],
    group: "Files",
    keywords: "extract & transform bam cram ubam fastq",
  },
  {
    slug: "coverage-sample",
    get label() {
      return message("next.data.catalog.quick-coverage-estimate");
    },
    ops: ["info/coverage-sample"],
    group: "Quality",
    keywords: "breadth depth sample windows",
  },
  {
    slug: "coverage",
    get label() {
      return message("next.data.catalog.detailed-coverage");
    },
    ops: ["info/calculate-coverage"],
    group: "Quality",
    keywords: "depth breadth bins targets bed",
  },
  {
    slug: "deepvariant",
    get label() {
      return message("next.data.catalog.deepvariant");
    },
    ops: ["call/small"],
    group: "Call variants",
    keywords: "google deep learning",
  },
  {
    slug: "dfasta-compare",
    get label() {
      return message("next.data.catalog.compare-dfasta");
    },
    ops: ["raw/compare"],
    group: "Quality",
    keywords: "dfasta dfna compare microarray concordance differences",
  },
  {
    slug: "dfasta-phase",
    get label() {
      return message("next.data.catalog.trio-phase-dfasta");
    },
    ops: ["raw/phase"],
    group: "Extract",
    keywords: "dfasta dfna hfna trio duo phase mendelian haploid parents",
  },
  {
    slug: "diploid-consensus",
    get label() {
      return message("next.data.catalog.diploid-consensus-fasta-dfna");
    },
    ops: ["consensus/dfasta", "consensus/to-gvcf"],
    group: "Extract",
    keywords: "generate dfasta dfna diploid consensus fasta consensus dfasta from-fasta gvcf",
  },
  {
    slug: "file-info",
    get label() {
      return message("next.data.catalog.file-info-reference");
    },
    ops: ["info", "bam/identify", "fastq/info", "vcf/info", "info/chip", "raw/info"],
    group: "Quality",
    keywords: "analyze & report identify integrity header md5 dfasta dfna",
  },
  {
    slug: "filter-vcf",
    get label() {
      return message("next.data.catalog.filter-variants");
    },
    ops: ["vcf/filter"],
    group: "Annotate",
  },
  {
    slug: "freebayes",
    get label() {
      return message("next.data.catalog.freebayes");
    },
    ops: ["call/small"],
    group: "Call variants",
    keywords: "haplotype bayesian",
  },
  {
    slug: "gatk",
    get label() {
      return message("next.data.catalog.gatk-haplotypecaller");
    },
    ops: ["call/small"],
    group: "Call variants",
    keywords: "broad java",
  },
  {
    slug: "gene",
    get label() {
      return message("next.data.catalog.gene-page");
    },
    ops: ["info/gene"],
    group: "Quality",
  },
  {
    slug: "impute",
    get label() {
      return message("next.data.catalog.imputation");
    },
    ops: ["call/impute"],
    group: "Call variants",
    keywords: "glimpse beagle low pass kit",
  },
  {
    slug: "merge-reads",
    get label() {
      return message("next.data.catalog.merge-read-files");
    },
    ops: ["reads/merge"],
    group: "Files",
  },
  {
    slug: "merge-vcf",
    get label() {
      return message("next.data.catalog.merge-variant-calls");
    },
    ops: ["vcf/merge"],
    group: "Files",
  },
  {
    slug: "methylation",
    get label() {
      return message("next.data.catalog.methylation");
    },
    ops: ["methylation/pileup"],
    group: "Reports",
    keywords: "5mc 5hmc cpg modkit epigenetics nanopore",
  },
  {
    slug: "microarray",
    get label() {
      return message("next.data.catalog.dna-test-files");
    },
    ops: ["microarray"],
    group: "Extract",
    keywords: "generate microarray files dna test raw kit 23andme ancestrydna ftdna gedmatch",
  },
  {
    slug: "mt-haplogroup",
    get label() {
      return message("next.data.catalog.mtdna-haplogroup");
    },
    ops: ["lineage/mt"],
    group: "Lineage",
    keywords: "haplogrep phylotree mitotree maternal",
  },
  {
    slug: "mtdna",
    get label() {
      return message("next.data.catalog.mitochondrial-dna");
    },
    ops: ["consensus/mt", "call/mt", "reads/extract"],
    group: "Extract",
    keywords: "mtdna fasta yfull mitochondria",
  },
  {
    slug: "multiqc",
    get label() {
      return message("next.data.catalog.combined-quality-report");
    },
    ops: ["qc/multiqc", "qc/multiqc-metrics"],
    group: "Quality",
  },
  {
    slug: "panel-audit",
    get label() {
      return message("next.data.catalog.research-panel-audit");
    },
    ops: ["health/panel/audit"],
    group: "Reports",
  },
  {
    slug: "panel-bed",
    get label() {
      return message("next.data.catalog.gene-panel-bed");
    },
    ops: ["health/panel/bed"],
    group: "Long reads",
  },
  {
    slug: "pet-align",
    get label() {
      return message("next.data.catalog.dog-or-cat-genome");
    },
    ops: ["pet-align"],
    group: "Align",
    keywords: "pet fastq dog cat align",
  },
  {
    slug: "pgs",
    get label() {
      return message("next.data.catalog.polygenic-scores");
    },
    ops: ["health/pgs"],
    group: "Reports",
    keywords: "prs pgs catalog trait risk",
  },
  {
    slug: "pharmacogenomics",
    get label() {
      return message("next.data.catalog.pharmacogenomics");
    },
    ops: ["health/pgx"],
    group: "Annotate",
    keywords: "pharmcat medicines drugs cpic cyp2c19",
  },
  {
    slug: "pharmgkb",
    get label() {
      return message("next.data.catalog.drug-response-annotations");
    },
    ops: ["annotate/pharmgkb"],
    group: "Annotate",
  },
  {
    slug: "phase",
    get label() {
      return message("next.data.catalog.phase-variants");
    },
    ops: ["call/phase"],
    group: "Call variants",
    keywords: "whatshap longphase haplotag",
  },
  {
    slug: "read-quality",
    get label() {
      return message("next.data.catalog.read-quality");
    },
    ops: ["qc/fastqc", "qc/fastp"],
    group: "Quality",
    keywords: "fastqc fastp multiqc adapters",
  },
  {
    slug: "read-subset",
    get label() {
      return message("next.data.catalog.random-read-subset");
    },
    ops: ["reads/subset"],
    group: "Extract",
  },
  {
    slug: "region",
    get label() {
      return message("next.data.catalog.region-or-gene");
    },
    ops: ["reads/extract"],
    group: "Extract",
    keywords: "gene brca bam subset",
  },
  {
    slug: "relatedness",
    get label() {
      return message("next.data.catalog.relatedness");
    },
    ops: ["ancestry/relate"],
    group: "Quality",
    keywords: "somalier family sample swap kinship",
  },
  {
    slug: "repair-ftdna",
    get label() {
      return message("next.data.catalog.repair-familytreedna-files");
    },
    ops: ["reads/repair", "vcf/repair"],
    group: "Files",
    keywords: "ftdna gatk filter",
  },
  {
    slug: "report",
    get label() {
      return message("next.data.catalog.personal-report");
    },
    ops: ["report"],
    group: "Reports",
    keywords: "analyze & report summary findings acmg secondary",
  },
  {
    slug: "research-acmg",
    get label() {
      return message("next.data.catalog.research-acmg-classes");
    },
    ops: ["health/acmg"],
    group: "Annotate",
  },
  {
    slug: "sample-facts",
    get label() {
      return message("next.data.catalog.sample-facts");
    },
    ops: ["sample/show", "sample/set", "sample/unset"],
    group: "Files",
    keywords: "overrides sex platform workspace",
  },
  {
    slug: "scores",
    get label() {
      return message("next.data.catalog.frequencies-and-scores");
    },
    ops: [
      "annotate/gnomad",
      "annotate/revel",
      "annotate/alphamissense",
      "annotate/cadd",
      "annotate/spliceai",
      "annotate/gerp",
      "annotate/phylop",
    ],
    group: "Annotate",
  },
  {
    slug: "sign-verify",
    get label() {
      return message("next.data.catalog.checksums-signatures");
    },
    ops: ["sign/create", "sign/verify"],
    group: "Files",
    keywords: "sha256 sign verify integrity",
  },
  {
    slug: "sort-index",
    get label() {
      return message("next.data.catalog.sort-index");
    },
    ops: [
      "reads/sort",
      "reads/index",
      "reads/unsort",
      "reads/unindex",
      "vcf/sort",
      "vcf/index",
      "vcf/compress",
      "ref/index",
    ],
    group: "Files",
  },
  {
    slug: "structural-variants",
    get label() {
      return message("next.data.catalog.structural-variants");
    },
    ops: ["call/sv"],
    group: "Call variants",
    keywords: "delly sniffles pbsv large deletions",
  },
  {
    slug: "sv-frequency",
    get label() {
      return message("next.data.catalog.structural-variant-frequencies");
    },
    ops: ["annotate/gnomad-sv"],
    group: "Annotate",
  },
  {
    slug: "trio",
    get label() {
      return message("next.data.catalog.family-trio");
    },
    ops: ["vcf/trio"],
    group: "Call variants",
    keywords: "de novo recessive compound heterozygous parents",
  },
  {
    slug: "typing",
    get label() {
      return message("next.data.catalog.gene-typing");
    },
    ops: ["health/hla", "health/cyp2d6", "health/smn", "health/repeats"],
    group: "Annotate",
  },
  {
    slug: "unmapped",
    get label() {
      return message("next.data.catalog.unmapped-reads");
    },
    ops: ["reads/extract"],
    group: "Extract",
    keywords: "microbiome bacteria virus kraken",
  },
  {
    slug: "variant-table",
    get label() {
      return message("next.data.catalog.variant-table");
    },
    ops: ["vcf/export"],
    group: "Annotate",
    keywords: "spreadsheet sqlite tsv parquet search",
  },
  {
    slug: "vcf-quality",
    get label() {
      return message("next.data.catalog.vcf-quality");
    },
    ops: ["qc/vcf"],
    group: "Quality",
    keywords: "ti/tv heterozygosity stats",
  },
  {
    slug: "vep",
    get label() {
      return message("next.data.catalog.vep");
    },
    ops: ["annotate/vep"],
    group: "Annotate",
    keywords: "variant effect predictor consequence gene transcript ensembl vep-rs",
  },
  {
    slug: "y-chromosome",
    get label() {
      return message("next.data.catalog.y-chromosome");
    },
    ops: ["reads/extract", "call/y"],
    group: "Extract",
    keywords: "ydna yfull big y",
  },
  {
    slug: "y-haplogroup",
    get label() {
      return message("next.data.catalog.y-haplogroup");
    },
    ops: ["lineage/y"],
    group: "Lineage",
    keywords: "yleaf yfull ftdna isogg paternal",
  },
  {
    slug: "y-str",
    get label() {
      return message("next.data.catalog.y-str-markers");
    },
    ops: ["lineage/y-str"],
    group: "Lineage",
    keywords: "ftdna yseq y-111 surname",
  },
  {
    slug: "yfull",
    get label() {
      return message("next.data.catalog.yfull-upload");
    },
    ops: ["reads/extract"],
    group: "Extract",
    keywords: "yfull y-mt t2t chm13 y chromosome mtdna bam upload",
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
const groupCopy: Record<string, string> = {
  Files: "next.tools.groups.files",
  Align: "next.tools.groups.align",
  "Long reads": "next.tools.groups.longReads",
  "Call variants": "next.tools.groups.callVariants",
  Quality: "next.tools.groups.quality",
  Annotate: "next.tools.groups.annotate",
  Reports: "next.tools.groups.reports",
  Extract: "next.tools.groups.extract",
  Lineage: "next.tools.groups.lineage",
};
export const toolGroup = (group: string) => message(groupCopy[group] ?? group);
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
    "compare-raw",
    "dfasta-compare",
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
    "microarray",
    "diploid-consensus",
    "dfasta-phase",
    "yfull",
    "mtdna",
    "y-chromosome",
    "region",
    "unmapped",
    "read-subset",
    "chromosome-set",
    "consensus",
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

export function toolForOperation(op: string, slug?: string) {
  const tools = [...catalog, ...taskOnlyTools];
  const preferred = tools.find(
    (tool) => tool.slug === slug && (tool.ops.includes(op) || (slug === "scores" && op === "annotate/chain"))
  );
  return preferred ?? tools.find(({ ops }) => ops.includes(op));
}

export function recipeReceiptHref(op: string, receipt: string, slug?: string, selector?: string) {
  if (!/^[A-Za-z0-9-]{1,64}$/.test(receipt)) return;
  const tool = toolForOperation(op, slug);
  if (tool) return toolTaskHref(tool.slug, { op, receipt, selector });
}

export const operationLabels: Record<string, string> = {
  get info() {
    return message("next.data.catalog.alignment-file-facts");
  },
  get "bam/identify"() {
    return message("next.data.catalog.identify-an-alignment-s-reference");
  },
  get "fastq/info"() {
    return message("next.data.catalog.fastq-file-facts");
  },
  get "vcf/info"() {
    return message("next.data.catalog.variant-file-facts");
  },
  get "info/chip"() {
    return message("next.data.catalog.dna-test-chip-facts");
  },
  get "raw/info"() {
    return message("next.data.catalog.dfasta-file-facts");
  },
  get "reads/sort"() {
    return message("next.data.catalog.coordinate-sort-and-index");
  },
  get "reads/index"() {
    return message("next.data.catalog.index-bam-or-cram");
  },
  get "reads/unsort"() {
    return message("next.data.catalog.make-an-unsorted-copy");
  },
  get "reads/unindex"() {
    return message("next.data.catalog.remove-alignment-index");
  },
  get "vcf/sort"() {
    return message("next.data.catalog.sort-vcf");
  },
  get "vcf/index"() {
    return message("next.data.catalog.index-vcf-or-bcf");
  },
  get "vcf/compress"() {
    return message("next.data.catalog.compress-vcf-with-bgzf");
  },
  get "ref/index"() {
    return message("next.data.catalog.index-reference-fasta");
  },
};
